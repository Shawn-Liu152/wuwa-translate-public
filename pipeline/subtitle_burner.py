"""Render deliverable subtitles into a separate MP4 with local FFmpeg.

This module deliberately has no Web dependency.  It accepts only trusted file
paths selected by the job manager and never exposes an FFmpeg command or stderr
through its public errors.
"""
from __future__ import annotations

import os
import json
import math
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from pipeline.parser.srt_parser import parse_srt, timestamp_to_ms


BLACK_OUTLINE_WHITE_2 = "black-outline-white-2-v1"
_PUBLIC_MESSAGES = {
    "ffmpeg_missing": "未安装 FFmpeg，无法生成带字幕视频",
    "ffprobe_missing": "未安装 FFprobe，无法验证带字幕视频",
    "libass_missing": "当前 FFmpeg 缺少字幕渲染支持（libass）",
    "font_missing": "未找到可用的中文字体，无法生成带字幕视频",
    "burn_input_missing": "生成带字幕视频所需的文件不存在",
    "burn_cancelled": "已取消生成带字幕视频",
    "burn_timeout": "生成带字幕视频超时，可稍后重试",
    "burn_failed": "生成带字幕视频失败，可稍后重试",
    "media_duration_unknown": "无法确认实际视频时长，请检查源视频后重试",
    "subtitle_media_end_invalid": "字幕超出实际视频时长，请重新保存字幕；起点越界需核对来源与时轴",
    "disk_budget_insufficient": "预计生成带字幕视频的峰值超过任务目录总配额，请清理旧任务或提高配额后重试",
    "disk_space_insufficient": "预计生成带字幕视频的磁盘空间不足，请清理磁盘或选择空间充足的任务目录后重试",
    "disk_space_unknown": "无法读取输出目录所在磁盘的可用空间，请检查目录权限后重试",
}


@dataclass(frozen=True)
class FontChoice:
    name: str
    path: Path


@dataclass(frozen=True)
class BurnStyle:
    width: int
    height: int
    font_name: str
    font_size: int
    outline: float
    margin: int
    backdrop: str = "outline"


@dataclass(frozen=True)
class BurnCapability:
    available: bool
    error_code: str | None
    message: str | None
    ffmpeg_path: str | None
    ffprobe_path: str | None
    font: FontChoice | None


@dataclass(frozen=True)
class EncoderChoice:
    name: str
    hardware: bool


@dataclass(frozen=True)
class EncoderProbe:
    name: str
    available: bool
    error_kind: str | None = None
    diagnostic: str = ""


@dataclass(frozen=True)
class MediaTrim:
    start_seconds: float
    duration_seconds: float

    def __post_init__(self):
        if (any(isinstance(x, bool) or not isinstance(x, (int, float))
                or not math.isfinite(x) for x in (self.start_seconds, self.duration_seconds))
                or self.start_seconds < 0 or self.duration_seconds <= 0
                or self.start_seconds + self.duration_seconds >= 360000):
            raise ValueError('Invalid absolute media trim')


@dataclass(frozen=True)
class BurnRequest:
    video_path: Path
    subtitle_path: Path
    output_path: Path
    trim: MediaTrim | None = None
    profile: str = "balanced"
    hardware_decode: bool = False
    concat_safe: bool = False
    faststart: bool = True
    subtitle_backdrop: str = "outline"

    def __post_init__(self):
        if self.profile not in {"balanced", "fast"}:
            raise ValueError("Unknown burn profile")
        if self.subtitle_backdrop not in {"outline", "box", "auto"}:
            raise ValueError("Unknown subtitle backdrop")
        if (type(self.hardware_decode) is not bool or type(self.concat_safe) is not bool
                or type(self.faststart) is not bool):
            raise ValueError("Burn decode/concat options must be boolean")


@dataclass(frozen=True)
class BurnResult:
    output_path: Path
    encoder: str
    duration_seconds: float | None
    diagnostic_path: Path | None = None


class BurnError(RuntimeError):
    """A stable, public-safe subtitle rendering failure."""

    def __init__(self, error_code: str):
        self.error_code = error_code
        self.diagnostic_path: Path | None = None
        super().__init__(_PUBLIC_MESSAGES.get(error_code, _PUBLIC_MESSAGES["burn_failed"]))


def style_for_resolution(
    width: int,
    height: int,
    *,
    font_name: str,
    backdrop: str = "outline",
) -> BurnStyle:
    """Return the confirmed black-outline/white-fill or translucent-box preset."""
    width = max(1, int(width))
    height = max(1, int(height))
    if backdrop not in {"outline", "box"}:
        backdrop = "outline"
    return BurnStyle(
        width=width,
        height=height,
        font_name=font_name,
        font_size=max(32, min(84, round(height * 0.06))),
        outline=max(2.0, min(6.0, round(height * 0.004, 1))),
        margin=max(24, min(84, round(height / 18))),
        backdrop=backdrop,
    )


def detect_bottom_hardsub(
    ffmpeg_path: str,
    video_path: Path,
    duration_seconds: float,
) -> bool:
    """Fast 3-frame heuristic checking whether source video carries bright bottom hardsubs.

    Samples 3 timestamps across the bottom 18% band (center 60% width) as raw
    luma bytes. High contrast edge transitions between very bright pixels (>=225)
    and dark outlines (<=45) across >=2 sampled frames indicates existing bottom
    burned-in captions, triggering a clean semi-transparent dark backdrop box
    so Chinese subtitles remain legible without clashing.
    """
    if not ffmpeg_path or not duration_seconds or duration_seconds < 4.0:
        return False
    hits = 0
    sample_w, sample_h = 320, 48
    for frac in (0.15, 0.30, 0.45, 0.65, 0.82):
        ts = max(1.0, min(duration_seconds - 1.0, duration_seconds * frac))
        cmd = [
            ffmpeg_path, "-hide_banner", "-loglevel", "error",
            "-ss", f"{ts:.2f}", "-i", str(video_path),
            "-frames:v", "1",
            "-vf", f"crop=iw*0.60:ih*0.18:iw*0.20:ih*0.80,scale={sample_w}:{sample_h},format=gray",
            "-f", "rawvideo", "pipe:1",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=8, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        buf = proc.stdout
        if proc.returncode != 0 or len(buf) < sample_w * sample_h:
            continue
        bright_edges = 0
        for row in range(sample_h):
            base = row * sample_w
            for col in range(sample_w - 2):
                a, b, c = buf[base + col], buf[base + col + 1], buf[base + col + 2]
                if (a >= 210 and (b <= 75 or c <= 75)) or (c >= 210 and (a <= 75 or b <= 75)):
                    bright_edges += 1
        if bright_edges >= 180:
            hits += 1
    return hits >= 2


def _ass_timestamp(value: str) -> str:
    centiseconds = timestamp_to_ms(value) // 10
    hours, remainder = divmod(centiseconds, 360_000)
    minutes, remainder = divmod(remainder, 6_000)
    seconds, hundredths = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{hundredths:02d}"


def _ass_text(value: str) -> str:
    # Braces introduce ASS override tags. Escaping them prevents translated
    # subtitle text from becoming renderer instructions.
    return (
        str(value)
        .replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", r"\N")
    )


def write_ass(source: Path, output: Path, style: BurnStyle, *, allow_empty: bool = False) -> None:
    """Convert SRT timing/text to a fixed, injection-safe ASS presentation."""
    subtitles = parse_srt(str(source))
    if not subtitles and not allow_empty:
        raise BurnError("burn_input_missing")
    if style.backdrop == "box":
        border_style = 3
        outline_colour = "&H22000000"
        back_colour = "&H22000000"
        outline_width = max(8.0, style.outline * 2.2)
    else:
        border_style = 1
        outline_colour = "&H00000000"
        back_colour = "&H00000000"
        outline_width = style.outline
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {style.width}\n"
        f"PlayResY: {style.height}\n"
        "ScaledBorderAndShadow: yes\n"
        "WrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,"
        "OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,"
        "ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,"
        "MarginR,MarginV,Encoding\n"
        "Style: BlackOutlineWhite2,"
        f"{style.font_name},{style.font_size},&H00FFFFFF,&H00FFFFFF,"
        f"{outline_colour},{back_colour},-1,0,0,0,100,100,0,0,{border_style},"
        f"{outline_width:.1f},0.0,2,{style.margin},{style.margin},"
        f"{style.margin},1\n\n"
        "[Events]\n"
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,"
        "Effect,Text\n"
    )
    events = [
        "Dialogue: 0,"
        f"{_ass_timestamp(item.start)},{_ass_timestamp(item.end)},"
        "BlackOutlineWhite2,,0,0,0,,"
        f"{_ass_text(item.text)}"
        for item in subtitles
    ]
    output.write_text(header + "\n".join(events) + "\n", encoding="utf-8", newline="\n")


def _font_directories() -> list[Path]:
    roots: list[Path] = []
    windows_dir = os.getenv("WINDIR", "").strip()
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if windows_dir:
        roots.append(Path(windows_dir) / "Fonts")
    if local_app_data:
        roots.append(Path(local_app_data) / "Microsoft" / "Windows" / "Fonts")
    roots.extend((Path("/usr/share/fonts"), Path("/usr/local/share/fonts")))
    return roots


def find_chinese_font() -> FontChoice | None:
    """Find a redistributable-first or installed system Chinese font."""
    candidates = (
        ("Noto Sans CJK SC", "NotoSansCJKsc-Black.otf"),
        ("Noto Sans CJK SC", "NotoSansCJKsc-Bold.otf"),
        ("Source Han Sans SC", "SourceHanSansSC-Heavy.otf"),
        ("Source Han Sans SC", "SourceHanSansSC-Bold.otf"),
        ("Microsoft YaHei", "msyhbd.ttc"),
        ("Microsoft YaHei", "msyh.ttc"),
        ("SimHei", "simhei.ttf"),
    )
    for directory in _font_directories():
        for name, filename in candidates:
            path = directory / filename
            if path.is_file() and not path.is_symlink():
                return FontChoice(name=name, path=path)
    return None


_FILTER_LOCK = threading.Lock()
_FILTER_OK: dict[tuple, float] = {}


def _filter_key(ffmpeg):
    try:
        path = Path(ffmpeg).resolve(strict=True)
        info = path.stat()
    except (OSError, RuntimeError):
        return None
    return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _filter_failure(ffmpeg, ffprobe):
    # Share only a successful libass check, not font selection or GPU state.
    key = _filter_key(ffmpeg)
    with _FILTER_LOCK:
        if key is not None and _FILTER_OK.get(key, 0) > time.monotonic():
            return None
        try:
            result = subprocess.run(
                [str(ffmpeg), "-hide_banner", "-filters"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return BurnCapability(False, "burn_failed", _PUBLIC_MESSAGES["burn_failed"], str(ffmpeg), str(ffprobe), None)
        filters = f"{result.stdout}\n{result.stderr}"
        if result.returncode or not any(
            line.split()[1:2] in (["subtitles"], ["ass"])
            for line in filters.splitlines()
        ):
            return BurnCapability(False, "libass_missing", _PUBLIC_MESSAGES["libass_missing"], str(ffmpeg), str(ffprobe), None)
        if key is not None and key == _filter_key(ffmpeg):
            if len(_FILTER_OK) >= 16:
                _FILTER_OK.pop(next(iter(_FILTER_OK)))
            _FILTER_OK[key] = time.monotonic() + 60
    return None


def check_burn_capability(
    ffmpeg_path: str | None = None,
    ffprobe_path: str | None = None,
) -> BurnCapability:
    """Check local renderer dependencies without downloading anything."""
    ffmpeg = ffmpeg_path or shutil.which("ffmpeg")
    if not ffmpeg:
        return BurnCapability(False, "ffmpeg_missing", _PUBLIC_MESSAGES["ffmpeg_missing"], None, None, None)
    ffprobe = ffprobe_path or shutil.which("ffprobe")
    if not ffprobe:
        return BurnCapability(False, "ffprobe_missing", _PUBLIC_MESSAGES["ffprobe_missing"], str(ffmpeg), None, None)
    failure = _filter_failure(ffmpeg, ffprobe)
    if failure:
        return failure
    font = find_chinese_font()
    if font is None:
        return BurnCapability(False, "font_missing", _PUBLIC_MESSAGES["font_missing"], str(ffmpeg), str(ffprobe), None)
    return BurnCapability(True, None, None, str(ffmpeg), str(ffprobe), font)


_ENCODER_PROBES: dict[tuple, tuple[float, EncoderProbe]] = {}
_PROBE_LOCK = threading.RLock()


def _safe_diagnostic(value: str) -> str:
    value = re.sub(r"https?://\S+", "[URL]", value)
    value = re.sub(r"(?i)(authorization\s*[:=]\s*|api[_-]?key\s*[:=]\s*)\S+", r"\1[redacted]", value)
    value = re.sub(r"\bsk-[A-Za-z0-9_.-]+", "[redacted]", value)
    return value[-8192:]


def _stop_process(process: subprocess.Popen) -> None:
    """Reap owned children, including callback failures and cancellation."""
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _probe_key(ffmpeg_path: str, encoder: str) -> tuple:
    path = Path(ffmpeg_path)
    try:
        stat = path.stat()
        identity = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        identity = (None, None)
    return (str(path.resolve()), *identity, encoder)


def probe_encoder(
    ffmpeg_path: str,
    encoder: str,
    *,
    cancel_check: Callable[[], bool] | None = None,
    refresh: bool = False,
) -> EncoderProbe:
    """Actually encode one synthetic frame; a compiled encoder is insufficient.

    Successful probes last ten minutes, failures one minute. No user material
    is touched, and no media file or network request is created.
    """
    if encoder not in {"h264_nvenc", "h264_qsv", "h264_amf"}:
        raise ValueError("unsupported hardware encoder")
    cancelled = cancel_check or (lambda: False)
    key = _probe_key(ffmpeg_path, encoder)
    while not _PROBE_LOCK.acquire(timeout=0.1):
        if cancelled():
            raise BurnError("burn_cancelled")
    try:
        if cancelled():
            raise BurnError("burn_cancelled")
        cached = _ENCODER_PROBES.get(key)
        if not refresh and cached and time.monotonic() < cached[0]:
            return cached[1]
        command = [ffmpeg_path, "-hide_banner", "-nostdin", "-loglevel", "error",
                   "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=30",
                   "-frames:v", "1", "-pix_fmt", "yuv420p", "-c:v", encoder,
                   "-f", "null", "-"]
        process = None
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="replace", shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
            deadline = time.monotonic() + 6
            while True:
                if cancelled():
                    raise BurnError("burn_cancelled")
                if time.monotonic() >= deadline:
                    result = EncoderProbe(encoder, False, "encoder_probe_timeout")
                    break
                try:
                    _, stderr = process.communicate(timeout=0.2)
                    result = EncoderProbe(encoder, process.returncode == 0,
                        None if process.returncode == 0 else "encoder_probe_failed",
                        _safe_diagnostic(stderr or ""))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except (OSError, subprocess.SubprocessError) as error:
            result = EncoderProbe(encoder, False, "encoder_probe_unavailable", type(error).__name__)
        finally:
            if process is not None:
                _stop_process(process)
        if len(_ENCODER_PROBES) >= 128:
            _ENCODER_PROBES.pop(next(iter(_ENCODER_PROBES)))
        _ENCODER_PROBES[key] = (time.monotonic() + (600 if result.available else 60), result)
        return result
    finally:
        _PROBE_LOCK.release()


def select_encoder(
    ffmpeg_path: str,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> EncoderChoice:
    """Prefer hardware only after a real, short, cancellable encode succeeds."""
    for name in ("h264_nvenc", "h264_qsv", "h264_amf"):
        if probe_encoder(ffmpeg_path, name, cancel_check=cancel_check).available:
            return EncoderChoice(name=name, hardware=True)
    return EncoderChoice(name="libx264", hardware=False)


# Probe with one synthetic frame, never a user's source or task credentials.
_DECODER_LOCK = threading.Lock()
_DECODER_PROBES: dict[tuple, tuple[float, bool]] = {}
_DECODE_FORMATS = {
    "av1": ("libaom-av1", "ivf", "-cpu-used", "8"),
    "vp9": ("libvpx-vp9", "ivf", "-deadline", "realtime"),
    "h264": ("libx264", "h264", "-preset", "ultrafast"),
    "hevc": ("libx265", "hevc", "-preset", "ultrafast"),
}


def _decode_profile(ffprobe, path):
    try:
        data = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,pix_fmt,avg_frame_rate,r_frame_rate",
            "-of", "json", str(path)], capture_output=True, timeout=2, check=True)
        stream = json.loads(data.stdout)["streams"][0]
        return {key: str(stream.get(key, "")) for key in
                ("codec_name", "pix_fmt", "avg_frame_rate", "r_frame_rate")}
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, subprocess.SubprocessError):
        return {}


def _try_decoder(ffmpeg, codec, cancelled):
    encoder, container, option, value = _DECODE_FORMATS[codec]
    prefix = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
    commands = [
        ["-f", "lavfi", "-i", "color=s=320x240:r=30", "-frames:v", "1",
         "-c:v", encoder, option, value, "-threads", "1", "-f", container, "pipe:1"],
        ["-c:v", codec+"_cuvid", "-f", container, "-i", "pipe:0",
         "-frames:v", "1", "-vf", "format=nv12", "-f", "rawvideo", "pipe:1"],
    ]
    deadline = time.monotonic()+3
    data = None
    for cmd in commands:
        if cancelled():
            raise BurnError("burn_cancelled")
        child = subprocess.Popen(prefix+cmd, stdin=subprocess.PIPE if data else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            while time.monotonic() < deadline:
                if cancelled():
                    raise BurnError("burn_cancelled")
                try:
                    data, _ = child.communicate(input=data, timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    data = None  # communicate already sent the packet
            else:
                return False
            if child.returncode or not data:
                return False
        finally:
            _stop_process(child)
    return len(data) == 320*240*3//2


def probe_decoder(ffmpeg_path, codec, *, cancel_check=None, refresh=False):
    cancelled = cancel_check or (lambda: False)
    if codec not in _DECODE_FORMATS:
        return False
    key = _probe_key(shutil.which(ffmpeg_path) or ffmpeg_path, codec)
    deadline = time.monotonic() + 3
    while not _DECODER_LOCK.acquire(timeout=.1):
        if time.monotonic() > deadline:
            return False
        if cancelled():
            raise BurnError("burn_cancelled")
    try:
        if cancelled():
            raise BurnError("burn_cancelled")
        cached = _DECODER_PROBES.get(key)
        if cached and not refresh and time.monotonic() < cached[0]:
            return cached[1]
        try:
            available = _try_decoder(ffmpeg_path, codec, cancelled)
        except (OSError, subprocess.SubprocessError):
            available = False
        if len(_DECODER_PROBES) >= 64:
            _DECODER_PROBES.pop(next(iter(_DECODER_PROBES)))
        _DECODER_PROBES[key] = (time.monotonic()+(600 if available else 60), available)
        return available
    finally:
        _DECODER_LOCK.release()


def decoder_startup_failure(error, completed):
    detail = error.lower()
    return completed < 1.0 and any(marker in detail for marker in (
        "cuvid", "nvcuvid", "cuda", "hwaccel", "hwdownload", "device setup failed",
        "initializing decoder", "initialising decoder", "opening decoder",
        "failed to initialize decoder", "decoder initialization", "decoder init", "failed to open decoder", "decoder not found"))


def build_burn_command(
    request: BurnRequest,
    encoder: EncoderChoice,
    work_dir: Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    copy_audio: bool = True,
    decoder: str | None = None,
) -> list[str]:
    """Build an argv-only command using controlled names inside ``work_dir``."""
    del work_dir  # Paths are staged under fixed names by burn_subtitles.
    command = [
        ffmpeg_path,
        "-hide_banner",
        "-nostdin",
        "-y",
    ]
    if request.trim is not None:
        # Compressed preparation retains original PTS and keyframe preroll.
        # Absolute timestamp seeking decodes/discards preroll in this sole
        # video encoding pass. Audio is also trimmed by decoding, not copying.
        command.extend(("-seek_timestamp", "1", "-ss", str(request.trim.start_seconds)))
        copy_audio = False
    if decoder:
        if not request.hardware_decode or encoder.name != "h264_nvenc" or decoder not in _DECODE_FORMATS:
            raise ValueError("unsupported GPU decoder")
        command.extend(("-c:v", decoder + "_cuvid"))
    elif request.hardware_decode and encoder.name == "h264_nvenc":
        # CPU ASS accepts system frames. CUDA decoding downloads NV12 explicitly.
        command.extend(("-hwaccel", "cuda", "-hwaccel_output_format", "cuda"))
    command.extend(["-i", "input.mp4"])
    if request.trim is not None:
        command.extend(("-t", str(request.trim.duration_seconds)))
    command.extend([
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-vf",
        (("hwdownload,format=nv12," if not decoder and request.hardware_decode and encoder.name == "h264_nvenc" else "")
         + "ass=subtitles.ass:fontsdir=fonts"),
        "-c:v",
        encoder.name,
    ])
    if encoder.name == "libx264":
        command.extend(("-preset", "veryfast" if request.profile == "fast" else "medium", "-crf", "20"))
    elif encoder.name == "h264_nvenc":
        command.extend(("-preset", "p2" if request.profile == "fast" else "p3", "-tune", "hq", "-rc", "vbr", "-cq", "20", "-b:v", "0"))
        if request.profile == "fast":
            # Quality target stays CQ20; bound runaway bitrate on 1080p60 output.
            command.extend(("-maxrate", "24M", "-bufsize", "48M"))
    elif encoder.name == "h264_qsv":
        command.extend(("-global_quality", "20"))
    elif encoder.name == "h264_amf":
        command.extend(("-quality", "quality", "-qp_i", "20", "-qp_p", "20"))
    if request.concat_safe:
        copy_audio = False
        command.extend(("-pix_fmt", "yuv420p", "-g", "120", "-bf", "2"))
        if encoder.name == "libx264":
            command.extend(("-flags", "+cgop", "-sc_threshold", "0"))
        elif encoder.name == "h264_nvenc":
            command.extend(("-no-scenecut", "1", "-strict_gop", "1"))
    command.extend(("-c:a", "copy" if copy_audio else "aac"))
    if not copy_audio:
        command.extend(("-b:a", "192k"))
        if request.concat_safe:
            command.extend(("-ar", "48000", "-ac", "2"))
    if request.faststart:
        command.extend(("-movflags", "+faststart"))
    command.extend((
        "-progress",
        "pipe:1",
        "-nostats",
        "output.tmp.mp4",
    ))
    return command


def _probe_video(ffprobe_path: str, path: Path) -> tuple[int, int, float | None]:
    try:
        result = subprocess.run(
            [
                ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:format=duration",
                "-of",
                "default=noprint_wrappers=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise BurnError("burn_input_missing") from error
    values = {}
    if result.returncode:
        raise BurnError("burn_input_missing")
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    try:
        width = int(values["width"])
        height = int(values["height"])
    except (KeyError, TypeError, ValueError) as error:
        raise BurnError("burn_input_missing") from error
    try:
        duration = float(values.get("duration", ""))
    except ValueError:
        duration = None
    return width, height, duration if duration and math.isfinite(duration) and duration > 0 else None


def _stage_input(source: Path, destination: Path) -> None:
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def _validate_trim_media(ffprobe_path: str, path: Path, trim: MediaTrim,
                         width: int | None, height: int | None, *, output: bool) -> tuple[int, int]:
    """Reject truncated preparation or wrong final A/V timeline before publish."""
    try:
        result = subprocess.run([ffprobe_path, '-v', 'error', '-show_entries',
            'stream=codec_type,start_time,duration,width,height,avg_frame_rate',
            '-of', 'json', str(path)], capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=15, check=False)
        if result.returncode:
            raise ValueError
        streams = json.loads(result.stdout)['streams']
        video = next(x for x in streams if x.get('codec_type') == 'video')
        audio = next(x for x in streams if x.get('codec_type') == 'audio')
        dimensions = (video["width"], video["height"])
        if not all(type(d) is int and d > 0 for d in dimensions):
            raise ValueError
        if (output or width is not None or height is not None) and dimensions != (width, height):
            raise ValueError
        for stream in (video, audio):
            start = float(stream['start_time']); duration = float(stream['duration'])
            if not all(math.isfinite(x) for x in (start, duration)) or duration <= 0:
                raise ValueError
            if output:
                if abs(start) > .075 or abs(start + duration - trim.duration_seconds) > .15:
                    raise ValueError
            elif (start > trim.start_seconds + .05
                  or start + duration < trim.start_seconds + trim.duration_seconds - .05):
                raise ValueError
        return dimensions
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, StopIteration):
        raise BurnError('burn_input_missing' if not output else 'burn_failed') from None


def _run_ffmpeg(
    command: list[str],
    *,
    cwd: Path,
    duration_seconds: float | None,
    on_progress: Callable[[int], None],
    cancel_check: Callable[[], bool],
    diagnostics: list[dict] | None = None,
) -> int:
    process = subprocess.Popen(
        command,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    lines: queue.Queue[str | None] = queue.Queue()
    latest_completed_seconds = 0.0

    def read_progress() -> None:
        nonlocal latest_completed_seconds
        assert process.stdout is not None
        for line in process.stdout:
            if line.startswith("out_time_us="):
                try:
                    latest_completed_seconds = max(latest_completed_seconds,
                        int(line.partition("=")[2]) / 1_000_000)
                except (TypeError, ValueError):
                    pass
            lines.put(line.rstrip("\r\n"))
        lines.put(None)

    reader = threading.Thread(target=read_progress, name="subtitle-burn-progress", daemon=True)
    reader.start()
    error_lines: deque[str] = deque(maxlen=80)

    def read_errors() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            error_lines.append(line.rstrip("\r\n"))

    error_reader = threading.Thread(target=read_errors, name="subtitle-burn-errors", daemon=True)
    error_reader.start()
    timeout_seconds = max(300.0, min(14_400.0, (duration_seconds or 60.0) * 4.0 + 120.0))
    deadline = time.monotonic() + timeout_seconds
    last_progress = -1
    completed_seconds = 0.0
    error_code = None
    last_cancel_check = 0.0
    try:
        if cancel_check():
            error_code = "burn_cancelled"
            raise BurnError("burn_cancelled")
        last_cancel_check = time.monotonic()
        while process.poll() is None:
            now = time.monotonic()
            if now - last_cancel_check >= 0.2:
                last_cancel_check = now
                if cancel_check():
                    error_code = "burn_cancelled"
                    raise BurnError("burn_cancelled")
            if now >= deadline:
                error_code = "burn_timeout"
                raise BurnError("burn_timeout")
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                last_cancel_check = time.monotonic()
                if cancel_check():
                    error_code = "burn_cancelled"
                    raise BurnError("burn_cancelled")
                continue
            if line and line.startswith("out_time_us=") and duration_seconds:
                try:
                    completed_seconds = int(line.partition("=")[2]) / 1_000_000
                    progress = max(0, min(99, int(completed_seconds * 100 / duration_seconds)))
                except (TypeError, ValueError):
                    continue
                if progress > last_progress:
                    last_progress = progress
                    on_progress(progress)
        return int(process.returncode or 0)
    finally:
        _stop_process(process)
        reader.join(timeout=1)
        error_reader.join(timeout=1)
        if diagnostics is not None:
            diagnostics.append({"returncode": process.returncode,
                "stderr": _safe_diagnostic("\n".join(error_lines)),
                "completed_seconds": max(completed_seconds, latest_completed_seconds), "error_code": error_code})
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()


def hardware_startup_failure(error: str, completed: float, *, range_clip=False) -> bool:
    if not completed < 1.0:
        return False
    markers = ("nvenc", "nvcuda", "no capable devices", "driver does not support",
               "error initializing an internal mfx session", "failed to initialise vaapi",
               "amf", "cannot load", "unsupported device")
    if range_clip:
        markers += ("mfx session",)
    detail = error.lower()
    return any(marker in detail for marker in markers)


def burn_subtitles(
    request: BurnRequest,
    *,
    on_progress: Callable[[int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    retain_partial_check: Callable[[], bool] | None = None,
    storage_check: Callable[[dict], None] | None = None,
) -> BurnResult:
    """Render a separate MP4 and atomically publish it after validation."""
    progress_callback = on_progress or (lambda _value: None)
    is_cancelled = cancel_check or (lambda: False)
    video = Path(request.video_path)
    subtitles = Path(request.subtitle_path)
    output = Path(request.output_path)
    if any(not path.is_file() or path.is_symlink() for path in (video, subtitles)):
        raise BurnError("burn_input_missing")
    if is_cancelled():
        raise BurnError("burn_cancelled")
    source_bytes = video.stat().st_size
    storage_info = {"source_bytes": source_bytes, "duration_seconds": None,
                    "width": None, "height": None, "source_staged": False}
    if request.concat_safe:
        # A segment can read a many-hour source while encoding only minutes.
        # Test link support on the actual destination volume before requesting
        # storage; merely sharing a drive letter does not prove link support.
        parent = output.parent.absolute()
        while not parent.exists() and parent.parent != parent:
            parent = parent.parent
        probe_link = parent / f".subtitle-link-probe-{uuid.uuid4().hex}"
        storage_info["staging_copy_required"] = True
        try:
            os.link(video, probe_link)
            storage_info["staging_copy_required"] = False
        except OSError:
            pass
        finally:
            probe_link.unlink(missing_ok=True)

    def verify_storage() -> None:
        # The caller owns aggregate quotas and richer forecasts. Keep this
        # renderer independent of Web, with a minimum staging-space guard for
        # callers that do not supply a forecast callback.
        if is_cancelled():
            raise BurnError("burn_cancelled")
        if storage_check is not None:
            try:
                storage_check(dict(storage_info))
            except Exception as error:
                code = getattr(error, "error_code", None)
                if code in {"disk_budget_insufficient", "disk_space_insufficient", "disk_space_unknown"}:
                    raise BurnError(code) from None
                raise
            return
        existing = output.parent.absolute()
        try:
            while not existing.exists() and existing.parent != existing:
                existing = existing.parent
            free = shutil.disk_usage(existing).free
        except (OSError, ValueError):
            raise BurnError("disk_space_unknown") from None
        # Account for copy fallback rather than assuming hardlink support.
        staging_bytes = (0 if storage_info["source_staged"]
                         or storage_info.get("staging_copy_required") is False else source_bytes)
        if free < staging_bytes + 128 * 1024**2:
            raise BurnError("disk_space_insufficient")

    verify_storage()
    capability = check_burn_capability()
    if not capability.available:
        raise BurnError(capability.error_code or "burn_failed")
    assert capability.ffmpeg_path and capability.ffprobe_path and capability.font
    if request.trim is not None:
        width, height = _validate_trim_media(
            capability.ffprobe_path, video, request.trim, None, None, output=False,
        )
        duration = request.trim.duration_seconds
    else:
        width, height, duration = _probe_video(capability.ffprobe_path, video)
    if duration is None or not math.isfinite(duration) or duration <= 0:
        raise BurnError('media_duration_unknown')
    media_end_ms = math.floor(duration * 1000 + 1e-7)
    if any(timestamp_to_ms(cue.end) > media_end_ms for cue in parse_srt(str(subtitles))):
        raise BurnError('subtitle_media_end_invalid')
    storage_info.update(duration_seconds=duration, width=width, height=height)
    verify_storage()
    output.parent.mkdir(parents=True, exist_ok=True)
    work_dir = output.parent / f".subtitle-burn-{uuid.uuid4().hex}"
    work_dir.mkdir()
    staged_video = work_dir / "input.mp4"
    staged_ass = work_dir / "subtitles.ass"
    staged_output = work_dir / "output.tmp.mp4"
    fonts_dir = work_dir / "fonts"
    fonts_dir.mkdir()
    diagnostic_path = output.with_name(output.name + ".burn-diagnostic.json")
    receipt: dict = {"schema_version": 1, "completed": False, "actual_encoder": None,
        "duration_seconds": duration, "width": width, "height": height,
        "encoder_probes": [], "attempts": []}
    receipt.update(profile=request.profile, hardware_decode_requested=request.hardware_decode,
                   concat_safe=request.concat_safe)
    if request.trim is not None:
        receipt['media_trim'] = {'kind': 'compressed-range-v1',
            'original_start_seconds': request.trim.start_seconds,
            'duration_seconds': request.trim.duration_seconds}

    def save_diagnostic() -> None:
        # Stderr remains a local diagnostic. Public errors keep stable messages.
        temporary = diagnostic_path.with_name(diagnostic_path.name + f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, diagnostic_path)
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    try:
        _stage_input(video, staged_video)
        storage_info["source_staged"] = True
        _stage_input(capability.font.path, fonts_dir / capability.font.path.name)
        resolved_backdrop = request.subtitle_backdrop
        if resolved_backdrop == "auto":
            resolved_backdrop = (
                "box"
                if detect_bottom_hardsub(capability.ffmpeg_path, staged_video, duration)
                else "outline"
            )
        receipt["subtitle_backdrop"] = resolved_backdrop
        write_ass(
            subtitles,
            staged_ass,
            style_for_resolution(
                width, height, font_name=capability.font.name, backdrop=resolved_backdrop,
            ),
            allow_empty=request.concat_safe,
        )
        selected = select_encoder(capability.ffmpeg_path, cancel_check=is_cancelled)
        with _PROBE_LOCK:
            for name in ("h264_nvenc", "h264_qsv", "h264_amf"):
                known = _ENCODER_PROBES.get(_probe_key(capability.ffmpeg_path, name))
                if known:
                    result = known[1]
                    receipt["encoder_probes"].append({"name": name, "available": result.available,
                        "error_kind": result.error_kind, "diagnostic": result.diagnostic})
        decoder = None
        if request.hardware_decode and selected.name == "h264_nvenc" and request.trim is None:
            profile = _decode_profile(capability.ffprobe_path, video)
            receipt["source_stream"] = profile
            codec = profile.get("codec_name")
            if (profile.get("pix_fmt") == "yuv420p"
                    and profile.get("avg_frame_rate") not in ("", "0/0", None)
                    and profile["avg_frame_rate"] == profile.get("r_frame_rate")
                    and probe_decoder(capability.ffmpeg_path, codec, cancel_check=is_cancelled)):
                decoder = codec
        gpu_decode = bool(decoder) or (request.trim is not None and request.hardware_decode
                                       and selected.name == "h264_nvenc")
        receipt["decoder"] = decoder + "_cuvid" if decoder else ("cuda" if gpu_decode else None)
        attempts = [
            (selected, request.trim is None),
            *([(selected, request.trim is None)]
              if gpu_decode else []),
            *(
                [(EncoderChoice("libx264", False), request.trim is None)]
                if selected.hardware else []
            ),
            (EncoderChoice("libx264", False), False),
        ]
        used_encoder: EncoderChoice | None = None
        for attempt_index, (encoder, copy_audio) in enumerate(attempts):
            staged_output.unlink(missing_ok=True)
            # Re-check before CPU/audio fallback: an exhausted disk is not an
            # encoder incompatibility and must not trigger another full render.
            verify_storage()
            command = build_burn_command(
                replace(request, hardware_decode=gpu_decode and attempt_index == 0),
                encoder,
                work_dir,
                ffmpeg_path=capability.ffmpeg_path,
                copy_audio=copy_audio,
                **({"decoder": decoder} if decoder and attempt_index == 0 else {}),
            )
            attempt: list[dict] = []
            try:
                code = _run_ffmpeg(
                    command,
                    cwd=work_dir,
                    duration_seconds=duration,
                    on_progress=progress_callback,
                    cancel_check=is_cancelled,
                    diagnostics=attempt,
                )
            finally:
                for detail in attempt:
                    receipt["attempts"].append({"encoder": encoder.name, "copy_audio": copy_audio,
                        "hardware_decode": gpu_decode and attempt_index == 0, **detail})
            if code == 0 and staged_output.is_file() and staged_output.stat().st_size > 0:
                try:
                    if request.trim is None:
                        _probe_video(capability.ffprobe_path, staged_output)
                    else:
                        _validate_trim_media(capability.ffprobe_path, staged_output,
                            request.trim, width, height, output=True)
                except BurnError:
                    receipt["error_code"] = "encoded_output_invalid"
                    break
                used_encoder = encoder
                break
            detail = attempt[-1] if attempt else {}
            stderr = str(detail.get("stderr", "")).lower()
            startup = float(detail.get("completed_seconds", 0)) < 1.0
            if gpu_decode and attempt_index == 0 and decoder_startup_failure(
                    stderr, float(detail.get("completed_seconds", 0))):
                continue
            if encoder.hardware:
                if not hardware_startup_failure(stderr, float(detail.get("completed_seconds", 0))):
                    # A damaged source, late runtime error, or ASS failure is
                    # not fixed by another full CPU encoding pass.
                    break
                with _PROBE_LOCK:
                    key = _probe_key(capability.ffmpeg_path, encoder.name)
                    _ENCODER_PROBES[key] = (time.monotonic() + 60,
                        EncoderProbe(encoder.name, False, "encoder_startup_failed", stderr))
            elif not (copy_audio and startup and any(marker in stderr for marker in (
                    "codec not currently supported in container", "not supported in container",
                    "could not find tag for codec", "could not write header"))):
                break
        if used_encoder is None:
            raise BurnError("burn_failed")
        if is_cancelled() or (retain_partial_check and retain_partial_check()):
            raise BurnError("burn_cancelled")
        os.replace(staged_output, output)
        progress_callback(100)
        receipt.update(completed=True, actual_encoder=used_encoder.name)
        save_diagnostic()
        return BurnResult(output_path=output, encoder=used_encoder.name, duration_seconds=duration,
            diagnostic_path=diagnostic_path if diagnostic_path.is_file() else None)
    except BurnError as error:
        receipt["error_code"] = error.error_code
        save_diagnostic()
        error.diagnostic_path = diagnostic_path if diagnostic_path.is_file() else None
        raise
    finally:
        if not receipt["completed"]:
            save_diagnostic()
        if not (retain_partial_check and retain_partial_check()):
            shutil.rmtree(work_dir, ignore_errors=True)

"""Download YouTube media and auto English subtitles for a web job."""
from __future__ import annotations

import os
import html
import json
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

from pipeline.config import Config
from pipeline.pipeline_manifest import PipelineCancelled
from pipeline.languages import normalize_language_pair
from pipeline.video_range import boundary_audit_path, normalize_range, resolve_range, section_args, write_range_srt
from web.storage_preflight import (
    StorageEstimate, check_storage, estimate_download_storage,
)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be",
}
VIDEO_QUALITY_HEIGHTS = {
    "best": None,
    "2160": 2160,
    "1440": 1440,
    "1080": 1080,
    "720": 720,
    "480": 480,
}
BROWSER_COOKIE_SOURCES = {"chrome"}


class YouTubeAuthenticationRequired(RuntimeError):
    """An explicit downloader sign-in request, with a fixed public help code."""
    error_code = 'youtube_auth_required'


_PROGRESS_MARKER = "SUBTITLE_PROGRESS "
_METADATA_SIGNIN_HINT = 'ERROR: Sign in to confirm'
MEDIA_NO_PROGRESS_SECONDS = 90


class _MediaProgress:
    """A media-only idle deadline; status chatter does not renew it."""
    def __init__(self, output: Path, video_id: str):
        self.output, self.video_id = output, video_id
        self.last_progress = time.monotonic()
        self.next_scan = self.last_progress
        self.percent = self.media_seconds = -1.0
        self.sizes = self._sizes()

    def _sizes(self):
        sizes = {}
        for path in self.output.glob(f'{self.video_id}.*'):
            if (not _MEDIA_PROGRESS_FILE_RE.search(path.name)
                    or path.is_symlink()):
                continue
            try:
                if path.is_file(): sizes[path.name] = path.stat().st_size
            except OSError:
                continue  # A fragment can be renamed while sampling.
        return sizes

    def check(self, line=''):
        now = time.monotonic()
        match = re.match(r'^SUBTITLE_PROGRESS\s+(\d+(?:\.\d+)?)%', line.strip())
        if match:
            percent = float(match[1])
            if self.percent < percent <= 100:
                self.percent = percent; self.last_progress = now
        match = re.match(r'^\s*(?:frame=\s*\d+|size=\s*\d+).*?\btime=(\d+):(\d+):(\d+(?:\.\d+)?)',line)
        if match:
            seconds = int(match[1])*3600 + int(match[2])*60 + float(match[3])
            if seconds > self.media_seconds:
                self.media_seconds = seconds; self.last_progress = now
        if now >= self.next_scan:
            for name,size in self._sizes().items():
                if size > self.sizes.get(name,0): self.last_progress = now
                self.sizes[name] = max(size,self.sizes.get(name,0))
            self.next_scan = now + 1
        if now-self.last_progress >= MEDIA_NO_PROGRESS_SECONDS:
            raise RuntimeError('视频下载长时间无进展，已停止本次下载；请重试下载视频，已完成的字幕保留')


_VTT_TIMING_RE = re.compile(
    r"^\s*(?P<start>(?:\d+:)?\d{2}:\d{2}\.\d{3})\s+-->\s+"
    r"(?P<end>(?:\d+:)?\d{2}:\d{2}\.\d{3})(?:\s+.*)?$"
)
_VTT_INLINE_TIMESTAMP_RE = re.compile(
    r"<(?:\d+:)?\d{2}:\d{2}\.\d{3}>"
)
_VTT_RUBY_TEXT_RE = re.compile(r"<rt(?:\s[^>]*)?>.*?</rt>", re.IGNORECASE)
_VTT_TAG_RE = re.compile(r"</?[^>]+>")

# --- 下载失败分类 ----------------------------------------------------------
# 下载失败先分类、再按类别决定动作（画质降级 / 改用匿名 / ffmpeg 兜底合并），
# 而不是把 yt-dlp 的原始输出原样抛给用户。
FAILURE_YT_DLP_MISSING = "yt_dlp_missing"
FAILURE_COOKIE_DECRYPT = "cookie_decrypt"
FAILURE_RATE_LIMIT = "rate_limit"
FAILURE_BOT_CHALLENGE = "bot_challenge"
FAILURE_SESSION_RELOAD = "session_reload"
FAILURE_FORMAT = "format"
FAILURE_MERGE_CRASH = "merge_crash"
FAILURE_UNKNOWN = "unknown"

_SUMMARY_MAX_CHARS = 300
_PATH_REDACTED = "<路径已省略>"
# 只匹配「像文件系统路径」的片段，刻意不误伤 URL：
# (?<![\w:/]) 保证 http:// 之类不会被当成盘符路径或 POSIX 路径。
_WINDOWS_PATH_RE = re.compile(r"(?<![\w:/])[A-Za-z]:[\\/][^\s\"'|<>]*")
_POSIX_PATH_RE = re.compile(r"(?<![\w:/])/(?:[^\s\"'|<>]+/)+[^\s\"'|<>]*")

_VIDEO_FILE_SUFFIXES = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv"}
_AUDIO_FILE_SUFFIXES = {".m4a", ".opus", ".mp3", ".aac", ".ogg", ".flac"}
_MEDIA_PROGRESS_FILE_RE = re.compile(
    '(?:' + '|'.join(re.escape(suffix) for suffix in sorted(_VIDEO_FILE_SUFFIXES | _AUDIO_FILE_SUFFIXES))
    + r')(?:\.part(?:-Frag\d+)?(?:\.part)?)?$', re.IGNORECASE)
# yt-dlp 未合并完的残留分片形如 <id>.f616.mp4 / <id>.f251.m4a。
_FRAGMENT_RE = re.compile(r"\.f\d+\.", re.IGNORECASE)


def _redact_paths(text: str) -> str:
    """Strip filesystem paths from a message destined for the job log."""
    text = _WINDOWS_PATH_RE.sub(_PATH_REDACTED, text)
    return _POSIX_PATH_RE.sub(_PATH_REDACTED, text)


def _redact_download_output(text: str) -> str:
    # Media URLs may carry signed access tokens. They are never useful to a
    # public progress log; keep HTTP status and error categories instead.
    text = re.sub(r"https?://[^\s\"'<>]+", "<媒体地址已省略>", str(text), flags=re.I)
    text = re.sub(r"(?i)\b(?:cookie|authorization)\s*[:=]\s*[^\r\n]+", "<请求凭据已省略>", text)
    return _redact_paths(text)


def _summarize_yt_dlp_error(lines: list[str]) -> str:
    """Return one redacted, human-readable line describing the failure.

    yt-dlp 失败时往往吐出几十行进度与警告，全部回显会把真正的报错淹没掉。
    这里只取最有价值的一行：最后一条 ERROR:，其次最后一条 [youtube]/[download]。
    """
    candidates: list[str] = []
    for raw in lines:
        line = str(raw).strip()
        if not line:
            continue
        if line.startswith("ERROR:"):
            candidates.append(line)
        elif "[youtube]" in line or "[download]" in line:
            candidates.append(line)
    if candidates:
        summary = candidates[-1]
    else:
        non_empty = [str(raw).strip() for raw in lines if str(raw).strip()]
        summary = non_empty[-1] if non_empty else "未知错误"
    return _redact_download_output(summary)[:_SUMMARY_MAX_CHARS]


def _classify_download_failure(text: str) -> str:
    """Map a yt-dlp output tail to a failure kind.

    判定顺序刻意把「启动期故障」（模块缺失、Cookie 解密失败）排在风控之前，
    否则一条 ModuleNotFoundError 也会被里面的 403/bot 关键字误伤。
    """
    lowered = str(text).casefold()
    if "no module named" in lowered and "yt_dlp" in lowered:
        return FAILURE_YT_DLP_MISSING
    if any(marker in lowered for marker in (
        "cookie database", "failed to decrypt", "could not decrypt",
    )):
        return FAILURE_COOKIE_DECRYPT
    if any(marker in lowered for marker in ("http error 429", "too many requests")):
        return FAILURE_RATE_LIMIT
    if any(marker in lowered for marker in (
        "sign in to confirm", "not a bot", "signature extraction failed",
        "http error 403", "decodeuricomponent",
    )):
        return FAILURE_BOT_CHALLENGE
    if "the page needs to be reloaded" in lowered:
        return FAILURE_SESSION_RELOAD
    if any(marker in lowered for marker in (
        "requested format is not available", "only images are available",
    )):
        return FAILURE_FORMAT
    if "'nonetype' object has no attribute 'lower'" in lowered:
        return FAILURE_MERGE_CRASH
    return FAILURE_UNKNOWN


def _build_quality_strategies(video_quality: str) -> list[dict]:
    """Return download strategies, best quality first.

    第二级刻意用单一流并去掉 --merge-output-format：合并阶段是 yt-dlp 最
    常见的硬失败点，单一流完全不经过合并。``[acodec!=none]`` 保证降级后
    仍然拿到带音轨的文件 —— 本地 Whisper 需要音频，无声视频没有意义。
    """
    height = VIDEO_QUALITY_HEIGHTS[video_quality]
    if height is None:
        fallback_format = "best[acodec!=none]/best"
    else:
        fallback_format = (
            f"best[height<={height}][acodec!=none]"
            f"/best[height<={height}]/best"
        )
    return [
        {
            "label": "最高画质（音视频合并）",
            "format": video_format_selector(video_quality),
            "merge_output_format": "mp4",
        },
        {
            "label": "单一流（无需合并，画质可能下降）",
            "format": fallback_format,
            "merge_output_format": None,
        },
    ]


def _installed_tool(name: str, excluded_dir: Path | None = None) -> str | None:
    """Search explicit absolute PATH directories, never cwd or task contents."""
    excluded = excluded_dir.resolve() if excluded_dir is not None else None
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = Path(entry.strip().strip('"'))
        if not directory.is_absolute():
            continue
        try:
            directory = directory.resolve()
            if excluded is not None and directory.is_relative_to(excluded):
                continue
            # Python 3.11's which() checks an absolute path literally before
            # applying PATHEXT. Enumerate suffixes within this one safe directory.
            suffixes = [""]
            if os.name == "nt":
                suffixes += [suffix for suffix in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
                             if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", suffix)]
            for suffix in suffixes:
                found = shutil.which(str(directory / (name + suffix)))
                if found:
                    candidate = Path(found).resolve()
                    if excluded is None or not candidate.is_relative_to(excluded):
                        return str(candidate)
        except (OSError, ValueError):
            continue
    return None


def _build_ffmpeg_args(output_dir: Path) -> list[str]:
    ffmpeg = _installed_tool("ffmpeg", output_dir)
    # An explicit missing location tells yt-dlp to proceed without FFmpeg;
    # omitting the option would let its nested process search task cwd again.
    location = ffmpeg or str(Path(__file__).resolve().parents[1] / "runtime" / "bin")
    return ["--ffmpeg-location", location]


def _build_js_runtime_args(output_dir: Path | None = None) -> list[str]:
    """Declare the local JS runtime yt-dlp should use to solve challenges.

    只声明 runtime，不显式打开 --remote-components ejs:github：那会让
    yt-dlp 去 GitHub 拉组件，在国内网络下凭空多一个不稳定依赖；而默认
    行为已经足够（本机已验证匿名全自动下载可用）。
    """
    for runtime in ("deno", "node"):
        executable = _installed_tool(runtime, output_dir)
        if executable:
            return ["--no-js-runtimes", "--js-runtimes", f"{runtime}:{executable}"]
    return ["--no-js-runtimes"]


def validate_fragment_concurrency(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 8:
        raise ValueError("下载分片并发必须是1到8的整数")
    return value


def _try_range_with_fallback(*args, fallback_receipt: Path, emit=None, **kwargs):
    from web.range_media import RangeMediaError, try_download_range_clip
    from web.job_storage import atomic_json
    try:
        return try_download_range_clip(*args, **kwargs)
    except RangeMediaError as error:
        # Only the code crosses the transport boundary. Signed CDN URLs,
        # request headers and exception chains are never persisted.
        if error.error_code != "range_not_supported":
            raise
        atomic_json(fallback_receipt, {"schema_version": 1,
            "reason": error.error_code, "fallback": "yt_dlp",
            "permanent_range_unsupported": error.error_code == "range_not_supported",
            "capability_cached": False, "credentials_saved": False})
        if emit:
            emit(f"范围下载回退原生下载（{error.error_code}）")
        return None


def _build_resilience_args(fragment_concurrency: int | None = None) -> list[str]:
    """Return yt-dlp network-resilience flags from ``Config``.

    单 worker 串行下载时，一条挂起的连接会堵死整条队列；yt-dlp 默认不设
    socket 超时，所以这里显式声明。UA 与 geo-bypass 会改变请求指纹，
    默认关闭，只有 env 显式打开才拼进命令。
    """
    args: list[str] = []
    if Config.YTDLP_SOCKET_TIMEOUT > 0:
        args += ["--socket-timeout", f"{Config.YTDLP_SOCKET_TIMEOUT:g}"]
    if Config.YTDLP_RETRY_SLEEP_SECONDS > 0:
        args += ["--retry-sleep", f"{Config.YTDLP_RETRY_SLEEP_SECONDS:g}"]
    concurrency = validate_fragment_concurrency(
        Config.YTDLP_CONCURRENT_FRAGMENTS if fragment_concurrency is None else fragment_concurrency)
    if concurrency > 1:
        args += ["--concurrent-fragments", str(concurrency)]
    if Config.YTDLP_USER_AGENT:
        args += ["--user-agent", Config.YTDLP_USER_AGENT]
    if Config.YTDLP_GEO_BYPASS:
        args.append("--geo-bypass")
    return args


def _pick_video_file(output_dir: Path, video_id: str) -> Path | None:
    """Locate the produced video file regardless of container."""
    matches = [
        path for path in output_dir.glob(f"{video_id}.*")
        if path.is_file()
        and path.stat().st_size > 0
        and path.suffix.casefold() in _VIDEO_FILE_SUFFIXES
        and '.prepared-' not in path.name.casefold()
    ]
    if not matches:
        return None

    def priority(path: Path) -> tuple[int, int, int, str]:
        name = path.name.casefold()
        return (
            # 规范名 <id>.mp4 优先：ffmpeg 兜底合并的产物就是它。
            0 if name == f"{video_id.casefold()}.mp4" else 1,
            # 其次排除未合并完的残留分片，避免把只有画面的 fXXX 当成成品。
            1 if _FRAGMENT_RE.search(path.name) else 0,
            0 if path.suffix.casefold() == ".mp4" else 1,
            name,
        )

    return min(matches, key=priority)


def _merge_with_ffmpeg(output_dir: Path, video_id: str, cancel_check=None,
                       storage_check=None) -> bool:
    """Re-mux / merge yt-dlp leftovers when its own merge step crashed.

    yt-dlp 合并崩溃时通常留下 ``<id>.fXXX.mp4`` 与 ``<id>.fXXX.m4a`` 分片。
    这里只做 ``-c copy``，不转码，也不去猜分片编号 —— 按后缀挑候选即可。
    找不到候选、或本机没有 ffmpeg 时返回 False，交给上层按普通失败处理。
    """
    ffmpeg = _installed_tool("ffmpeg", output_dir)
    if not ffmpeg:
        return False
    candidates = [
        path for path in output_dir.glob(f"{video_id}.*")
        if path.is_file() and path.stat().st_size > 0
    ]
    video_sources = sorted(
        path for path in candidates
        if path.suffix.casefold() in _VIDEO_FILE_SUFFIXES
    )
    audio_sources = sorted(
        path for path in candidates
        if path.suffix.casefold() in _AUDIO_FILE_SUFFIXES
    )
    target = output_dir / f"{video_id}.mp4"
    video_sources = [
        path for path in video_sources if path.resolve() != target.resolve()
    ]
    if not video_sources:
        return False
    for source in video_sources:
        if cancel_check and cancel_check():
            raise PipelineCancelled("任务已取消")
        source_bytes = source.stat().st_size
        if audio_sources:
            source_bytes += audio_sources[0].stat().st_size
        estimate = StorageEstimate("download", source_bytes, source_bytes, "metadata")
        if storage_check:
            storage_check(estimate)
        else:
            check_storage(estimate, output_dir)
        command = [ffmpeg, "-y", "-i", str(source)]
        if audio_sources:
            command += ["-i", str(audio_sources[0])]
        command += ["-c", "copy", "-f", "mp4", str(target)]
        try:
            if cancel_check is None:
                completed = subprocess.run(
                    command, env=_download_child_env(), stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                    errors="replace", timeout=900,
                )
            else:
                completed = subprocess.Popen(
                    command, env=_download_child_env(), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + 900
                while completed.poll() is None:
                    if cancel_check() or time.monotonic() >= deadline:
                        completed.terminate()
                        try:
                            completed.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            completed.kill()
                            completed.wait()
                        raise PipelineCancelled("任务已取消")
                    time.sleep(0.2)
                if cancel_check():
                    raise PipelineCancelled("任务已取消")
        except (OSError, subprocess.SubprocessError):
            continue
        if (
            completed.returncode == 0
            and target.is_file()
            and target.stat().st_size > 0
        ):
            # 合并成功，清掉被消费掉的分片，避免任务目录里留下半成品，
            # 也避免后续按后缀选片时误选只有画面/只有声音的残留文件。
            for leftover in video_sources + audio_sources:
                if not _FRAGMENT_RE.search(leftover.name):
                    continue
                try:
                    leftover.unlink()
                except OSError:
                    pass
            return True
    return False


def _stop_download_process_tree(process) -> None:
    """Stop yt-dlp plus its FFmpeg children; preserve their partial files."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            import ctypes
            buffer = ctypes.create_unicode_buffer(32768)
            length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
            if not length or length >= len(buffer):
                raise OSError("System directory unavailable")
            result = subprocess.run(
                [str(Path(buffer.value) / "taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=3, shell=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode == 0:
                process.wait(timeout=3)
                return
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
    process.kill()
    process.wait(timeout=3)


def _language_label(source_language: str) -> str:
    return {"en": "英语", "ja": "日语", "ko": "韩语"}.get(source_language, source_language)


def _project_runtime_deps_dir() -> Path:
    """Return the project root's ``.runtime_deps`` directory, if any."""
    return Path(__file__).resolve().parents[1] / ".runtime_deps"


def _download_child_env() -> dict[str, str]:
    """Pass OS/network support, never Python injection or provider secrets."""
    allowed = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
        "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
        "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
        "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    }
    return {name: value for name, value in os.environ.items() if name.upper() in allowed}


def _download_module_command() -> list[str]:
    """Isolate task cwd/user site while retaining the installed runtime layout.

    ``-I`` keeps the interpreter's venv/site-packages and embedded ``_pth``
    paths, but excludes cwd and Python environment injection. The source
    launcher's project-owned dependency directory is added explicitly because
    isolated mode deliberately ignores its PYTHONPATH setting. This directory,
    the interpreter and its site configuration are trusted installation files.
    """
    runtime_deps = _project_runtime_deps_dir()
    worker = Path(__file__).resolve().with_name('download_worker.py')
    return [sys.executable, '-I', str(worker), str(runtime_deps.resolve()) if runtime_deps.is_dir() else '']


def _display_download_line(line: str) -> str:
    """Localise the ASCII-only yt-dlp progress marker in the parent process."""
    line = _redact_download_output(line)
    if line.startswith(_PROGRESS_MARKER):
        return "下载进度 " + line[len(_PROGRESS_MARKER):]
    return line


def _vtt_timestamp_to_srt(value: str) -> str:
    """Convert a WebVTT timestamp to the strict timestamp used by our SRT parser."""
    parts = value.split(":")
    if len(parts) == 2:
        parts.insert(0, "00")
    if len(parts) != 3 or len(parts[0]) > 2:
        raise ValueError(f"不支持的 WebVTT 时间戳: {value}")
    timestamp = ":".join((parts[0].zfill(2), parts[1], parts[2])).replace(
        ".", ","
    )
    from pipeline.parser.srt_parser import timestamp_to_ms

    timestamp_to_ms(timestamp)
    return timestamp


def _clean_vtt_payload_line(value: str) -> str:
    value = _VTT_INLINE_TIMESTAMP_RE.sub("", value)
    value = _VTT_RUBY_TEXT_RE.sub("", value)
    value = _VTT_TAG_RE.sub("", value)
    return html.unescape(value).replace("\u00a0", " ").replace("\u200b", "").strip()


def convert_webvtt_to_srt(source: Path, destination: Path) -> Path:
    """Convert a YouTube WebVTT subtitle using only the Python standard library."""
    from pipeline.parser.srt_parser import Subtitle, save_srt

    raw = source.read_text(encoding="utf-8-sig")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    subtitles: list[Subtitle] = []
    for block in re.split(r"\n[ \t]*\n", raw.strip()):
        lines = [line.rstrip() for line in block.split("\n")]
        if not lines or lines[0].lstrip().startswith("WEBVTT"):
            continue
        if lines[0].strip().upper() in {"STYLE", "REGION"}:
            continue
        if lines[0].lstrip().upper().startswith("NOTE"):
            continue
        timing_index = next(
            (index for index, line in enumerate(lines[:2]) if _VTT_TIMING_RE.match(line)),
            None,
        )
        if timing_index is None:
            continue
        timing = _VTT_TIMING_RE.match(lines[timing_index])
        assert timing is not None
        payload_lines: list[str] = []
        for line in lines[timing_index + 1:]:
            cleaned = _clean_vtt_payload_line(line)
            if cleaned and (not payload_lines or cleaned != payload_lines[-1]):
                payload_lines.append(cleaned)
        payload = "\n".join(payload_lines)
        if not payload:
            continue
        subtitles.append(Subtitle(
            id=len(subtitles) + 1,
            start=_vtt_timestamp_to_srt(timing.group("start")),
            end=_vtt_timestamp_to_srt(timing.group("end")),
            text=payload,
        ))
    if not subtitles:
        raise ValueError("WebVTT 字幕中没有可转换的有效字幕")
    destination.parent.mkdir(parents=True, exist_ok=True)
    save_srt(str(destination), subtitles)
    return destination


def prepare_youtube_subtitles(
    source: Path, destination: Path, source_language: str = "en",
) -> Path:
    """Create a cleaned, de-rolled translation source without changing raw SRT."""
    from pipeline.parser.srt_parser import parse_srt, save_srt
    from pipeline.preprocess.dedupe import dedupe_youtube_subs

    subtitles = dedupe_youtube_subs(
        parse_srt(str(source)), source_language=source_language,
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    save_srt(str(destination), subtitles)
    return destination


def video_format_selector(video_quality: str) -> str:
    quality = str(video_quality).strip().lower()
    if quality not in VIDEO_QUALITY_HEIGHTS:
        raise ValueError("无效的视频清晰度")
    max_height = VIDEO_QUALITY_HEIGHTS[quality]
    if max_height is None:
        return "bestvideo+bestaudio/best"
    return (
        f"bestvideo[height<={max_height}]+bestaudio/"
        f"best[height<={max_height}]"
    )


def extract_video_id(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or host not in YOUTUBE_HOSTS:
        raise ValueError("请输入有效的 YouTube 视频链接")
    parts = [part for part in parsed.path.split("/") if part]
    video_id = ""
    if host.endswith("youtu.be"):
        video_id = parts[0] if parts else ""
    elif parsed.path.rstrip("/") == "/watch":
        video_id = parse_qs(parsed.query).get("v", [""])[0]
    elif parts and parts[0] in {"shorts", "live", "embed"}:
        video_id = parts[1] if len(parts) > 1 else ""
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise ValueError("请输入有效的 YouTube 视频链接")
    return video_id


def _subtitle_language_selector(source_language: str) -> str:
    """Return yt-dlp language patterns for the declared source language."""

    if source_language == "ja":
        # yt-dlp accepts comma-separated language expressions.  Request the
        # exact track first, then the common regional and generic ja-* forms.
        return "ja,ja-JP,ja.*"
    if source_language == "ko":
        return "ko,ko-KR,ko.*"
    if source_language == "en":
        return "en,en-orig"
    return source_language


def _pick_source_subtitle(
    output: Path, video_id: str, source_language: str,
) -> Path | None:
    """Choose one declared-language SRT/VTT without treating variants as English.

    An exact ``.ja.srt`` track is the normal manually supplied YouTube track.
    Regional tracks come next; files explicitly labelled as original/automatic
    fall behind them.  The remaining sort key makes selection deterministic.
    """

    matches = [
        path for path in output.glob(f"{video_id}*")
        if path.suffix.casefold() in {".srt", ".vtt"}
        if re.search(
            rf"\.{re.escape(source_language)}(?:[-_.]|\.(?:srt|vtt))",
            path.name,
            re.IGNORECASE,
        )
    ]
    if not matches:
        return None

    exact_suffixes = (
        f".{source_language}.srt",
        f".{source_language}.vtt",
    )
    regional_prefix = f".{source_language}-"

    def priority(path: Path) -> tuple[int, int, str]:
        name = path.name.casefold()
        extension_priority = 0 if path.suffix.casefold() == ".srt" else 1
        if any(name.endswith(suffix.casefold()) for suffix in exact_suffixes):
            return 0, extension_priority, name
        if name.startswith(video_id.casefold()) and regional_prefix in name:
            if any(marker in name for marker in ("-orig", "-auto", "-asr")):
                return 2, extension_priority, name
            return 1, extension_priority, name
        return 3, extension_priority, name

    return min(matches, key=priority)


def _same_contents(left: Path, right: Path) -> bool:
    if left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as a, right.open("rb") as b:
        while True:
            chunk = a.read(65536)
            if chunk != b.read(65536):
                return False
            if not chunk:
                return True


def _dedupe_subtitle_variants(
    output: Path, video_id: str, source_language: str, keep: Path,
) -> None:
    """Remove redundant same-language subtitle variants left by yt-dlp.

    ``--write-subs --write-auto-subs`` writes both the manually uploaded track
    (``<id>.<lang>.srt``) and the auto-generated original track
    (``<id>.<lang>-orig.srt``), which are often byte-identical.  Keep only the
    selected track plus any ``.cleaned``/``.aligned`` files. Only byte-identical
    copies may be removed; differing source evidence must remain available.
    """
    keep_resolved = keep.resolve()
    for path in output.glob(f"{video_id}*"):
        if path.suffix.casefold() not in {".srt", ".vtt"}:
            continue
        if path.resolve() == keep_resolved:
            continue
        if ".cleaned" in path.name or ".aligned" in path.name:
            continue
        if re.search(
            rf"\.{re.escape(source_language)}(?:[-_.]|\.(?:srt|vtt))",
            path.name,
            re.IGNORECASE,
        ):
            try:
                if _same_contents(path, keep):
                    path.unlink()
            except OSError:
                pass


_COVER_SLOTS = threading.BoundedSemaphore(3)


def _cover_bytes(video_id, proxy):
    """Public image host only, without redirects or task credentials."""
    import httpx
    with httpx.Client(timeout=3, follow_redirects=False, trust_env=False,
                      **({"proxy": proxy} if proxy else {})) as client:
        for size in ("maxresdefault", "sddefault", "hqdefault"):
            with client.stream("GET", f"https://i.ytimg.com/vi/{video_id}/{size}.jpg") as response:
                if response.status_code != 200 or response.headers.get("content-type", "").split(";")[0] != "image/jpeg":
                    continue
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > 6 * 1024 * 1024:
                        raise ValueError("image size limit")
                if len(data) > 1024 and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
                    return data
    raise ValueError("no public cover")


def _publish_cover(output, video_id, data):
    target = output / (video_id + ".jpg")
    temp = output / (".cover-" + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(data)
        # Atomic create. Never replace an existing file or follow a link.
        os.link(temp, target)
        return target
    finally:
        temp.unlink(missing_ok=True)


def request_cover(url, output, proxy="", publish=None):
    """Opportunistic companion to a media download. Never wait on the network."""
    import logging
    log = logging.getLogger(__name__)

    def run():
        try:
            video_id = extract_video_id(url)
            if not VIDEO_ID_RE.fullmatch(video_id):
                return
            data = _cover_bytes(video_id, proxy)
            if publish:
                publish(video_id, data)
            else:
                _publish_cover(Path(output), video_id, data)
        except Exception as error:
            log.info("跳过可选封面 (%s)", type(error).__name__)
        finally:
            _COVER_SLOTS.release()

    if not _COVER_SLOTS.acquire(blocking=False):
        log.info("封面下载繁忙，已跳过")
        return
    try:
        threading.Thread(target=run, daemon=True, name="youtube-cover").start()
    except Exception:
        _COVER_SLOTS.release()
        log.info("未能启动可选封面下载")


def _pick_thumbnail(output: Path, video_id: str) -> Path | None:
    """Return a browser-displayable native thumbnail without media conversion."""
    priorities = {
        ".jpg": 0,
        ".jpeg": 1,
        ".png": 2,
        ".webp": 3,
        ".avif": 4,
        ".gif": 5,
    }
    matches = [
        path for path in output.glob(f"{video_id}.*")
        if path.is_file()
        and path.stat().st_size > 0
        and path.suffix.casefold() in priorities
    ]
    return min(
        matches,
        key=lambda path: (priorities[path.suffix.casefold()], path.name.casefold()),
        default=None,
    )


def run_download(
    url: str,
    output_dir: str,
    proxy: str = "",
    download_video: bool = True,
    download_subtitles: bool = True,
    download_thumbnail: bool = True,
    video_quality: str = "1080",
    allow_missing_subtitles: bool = False,
    cookies_file: str = "",
    cookies_from_browser: str = "",
    emit: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    source_language: str = "en",
    storage_metadata: dict | None = None,
    probe_storage_metadata: bool = False,
    storage_check: Callable[[StorageEstimate], None] | None = None,
    clip_options: dict | None = None,
    prepare_for_burn: bool = False,
    fragment_concurrency: int | None = None,
) -> dict[str, str]:
    """Run yt-dlp in small explicit stages and return only verified artifacts.

    Output is streamed line-by-line so the caller sees progress in real time.
    If *cancel_check* returns True at any point, the subprocess is killed and
    a RuntimeError is raised.
    """
    video_id = extract_video_id(url)
    source_language = normalize_language_pair({
        "source_language": source_language,
    })["source_language"]
    video_quality = str(video_quality).strip().lower()
    # 校验清晰度取值（非法值在此抛出）；实际 format 由下载策略内部生成。
    video_format_selector(video_quality)
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)

    raw_emit = emit
    if raw_emit is not None:
        def emit(message):
            try:
                raw_emit(message)
            except (OSError, ValueError):
                pass  # Transient monitoring writes cannot abort a media worker.

    # Module loading must never search the job directory or caller PYTHONPATH.
    base = _download_module_command()

    prefix = base + [
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-update",
        "--newline",
        "--retries", "10",
        "--fragment-retries", "10",
        "--progress-template",
        "download:SUBTITLE_PROGRESS %(progress._percent_str)s | "
        "%(progress._speed_str)s | ETA %(progress._eta_str)s",
    ]
    # 网络弹性参数（socket 超时/重试间隔/分片并发）：防止一条挂起的连接
    # 堵死单 worker 串行队列。取值全部来自 env，见 Config.YTDLP_*。
    prefix += _build_resilience_args(fragment_concurrency)
    # 显式声明本机 JS runtime，让 yt-dlp 解 n/challenge 时不必回退猜测。
    prefix += _build_js_runtime_args(output)
    prefix += _build_ffmpeg_args(output)
    if proxy.strip():
        prefix += ["--proxy", proxy.strip()]
    if cookies_file.strip():
        cookie_path = Path(cookies_file).expanduser().resolve()
        if not cookie_path.is_file():
            raise ValueError("YouTube Cookie 文件不存在")
        prefix += ["--cookies", str(cookie_path)]
    browser = cookies_from_browser.strip().lower()
    if browser:
        if cookies_file.strip():
            raise ValueError("Cookie 文件和浏览器 Cookie 只能选择一种")
        if browser not in BROWSER_COOKIE_SOURCES:
            raise ValueError("不支持的浏览器 Cookie 来源")
        prefix += ["--cookies-from-browser", browser]
    authentication_enabled = bool(cookies_file.strip() or browser)

    artifacts: dict[str, str] = {}
    scope = normalize_range(clip_options or {})

    def _run_capture(
        args: list[str], label: str, command_prefix: list[str] | None = None,
        *, capture_metadata: bool = False, monitor_media: bool = False,
    ) -> tuple[bool, list[str]]:
        """Run yt-dlp, streaming output through *emit*, without raising.

        Returns ``(succeeded, collected_lines)`` so the video stage can retry
        with a different strategy instead of losing the diagnostic output.
        """
        if cancel_check and cancel_check():
            raise PipelineCancelled("任务已取消")
        if emit:
            emit(label)

        media_progress = _MediaProgress(output, video_id) if monitor_media else None

        popen_options = {
            "cwd": output,
            "env": _download_child_env(),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            popen_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_options["start_new_session"] = True
        process = subprocess.Popen(
            (command_prefix or prefix) + args, **popen_options)
        last_lines: list[str] = []
        metadata_signin_required = False
        from pipeline.process_output import OutputBuffer
        lines = OutputBuffer()

        def read_output() -> None:
            try:
                assert process.stdout is not None
                for raw_line in process.stdout:
                    if not lines.offer(raw_line):
                        break
            finally:
                lines.offer(None)

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        metadata_deadline = time.monotonic() + 60 if capture_metadata else None

        def stop_process() -> None:
            lines.stopped.set()
            _stop_download_process_tree(process)

        last_cancel_check: float | None = None
        last_progress_emit: float | None = None
        try:
            if cancel_check:
                if cancel_check():
                    stop_process()
                    raise PipelineCancelled("任务已取消")
                last_cancel_check = time.monotonic()
            while True:
                if cancel_check or metadata_deadline is not None:
                    now = time.monotonic()
                    if cancel_check and (last_cancel_check is None or now - last_cancel_check >= 0.15):
                        last_cancel_check = now
                        if cancel_check():
                            stop_process()
                            raise PipelineCancelled("任务已取消")
                    if metadata_deadline is not None and now >= metadata_deadline:
                        stop_process()
                        reader.join(timeout=1)
                        return False, ["视频空间元数据预检超时"]
                if media_progress is not None:
                    media_progress.check()
                try:
                    line = lines.get(timeout=0.2)
                except queue.Empty:
                    if cancel_check:
                        last_cancel_check = time.monotonic()
                        if cancel_check():
                            stop_process()
                            raise PipelineCancelled("任务已取消")
                    if process.poll() is not None and not reader.is_alive():
                        break
                    continue
                if line is None:
                    break
                if media_progress is not None:
                    media_progress.check(line)
                if capture_metadata:
                    # dump-single-json includes signed media URLs/cookie-bearing
                    # headers. It is strictly private and never reaches emit/logs.
                    line = line.strip()
                    if line.startswith('ERROR:') and 'sign in to confirm' in line.casefold():
                        metadata_signin_required = True
                    if line.startswith("{") and len(line) <= 4 * 1024**2:
                        last_lines.append(line)
                        if len(last_lines) > 2:
                            last_lines.pop(0)
                    continue
                raw_stripped = line.strip()
                is_progress = raw_stripped.startswith(_PROGRESS_MARKER)
                line = _display_download_line(raw_stripped)
                if not line:
                    continue
                if is_progress:
                    now_emit = time.monotonic()
                    is_complete = "100%" in raw_stripped or "100.0%" in raw_stripped
                    if (
                        last_progress_emit is not None
                        and not is_complete
                        and (now_emit - last_progress_emit) < 0.8
                    ):
                        continue
                    last_progress_emit = now_emit
                if emit:
                    emit(line)
                last_lines.append(line)
                if len(last_lines) > 20:
                    last_lines.pop(0)

            # EOF is not process termination. Continue enforcing cancellation
            # and the metadata deadline if a child closed stdout early.
            while process.poll() is None:
                if cancel_check and cancel_check():
                    stop_process()
                    raise PipelineCancelled("任务已取消")
                if metadata_deadline is not None and time.monotonic() >= metadata_deadline:
                    stop_process()
                    return False, ["视频空间元数据预检超时"]
                if media_progress is not None:
                    media_progress.check()
                time.sleep(0.1)
            process.wait()
            reader.join(timeout=1)
            if capture_metadata and process.returncode:
                # Failed private JSON is not diagnostic text: its title may
                # resemble an error and headers must never reach summaries.
                return False, [_METADATA_SIGNIN_HINT] if metadata_signin_required else []
            return (not process.returncode, last_lines)
        finally:
            try:
                stop_process()
            except (OSError, subprocess.SubprocessError):
                pass
            reader.join(timeout=1)
            if process.stdout is not None:
                process.stdout.close()


    def _raise_failure(label: str, lines: list[str]) -> None:
        """Classify collected output and raise the matching user-facing error."""
        kind = _classify_download_failure("\n".join(lines[-10:]))
        if kind == FAILURE_YT_DLP_MISSING:
            # 下载组件缺失是环境问题，必须保留根因而非吞成通用错误。
            # 消息为本地生成、不含路径，符合安全边界。
            raise RuntimeError(
                "下载组件未就绪：当前运行环境缺少 yt_dlp 模块，"
                "请先运行 install_web.bat 安装依赖后重启工作台"
            )
        if browser and kind == FAILURE_COOKIE_DECRYPT:
            raise RuntimeError(
                "无法读取 Google Chrome Cookie。请完全退出 Chrome（包括"
                "后台进程）后重试；若仍失败，请直接粘贴 cookies.txt 内容"
            )
        if kind in (FAILURE_RATE_LIMIT, FAILURE_BOT_CHALLENGE):
            # A bare 403/signature failure is not evidence of a login demand.
            # Preserve the existing handling, but type concrete sign-in output
            # so the job boundary does not erase its existing recovery action.
            error_type = (YouTubeAuthenticationRequired
                          if 'sign in to confirm' in '\n'.join(lines[-10:]).casefold()
                          else RuntimeError)
            if authentication_enabled:
                raise error_type(
                    "YouTube 仍拒绝当前 Cookie。请先在所选浏览器登录 "
                    "YouTube；若 Chrome 读取失败，请关闭浏览器后重试，"
                    "或改为粘贴最新的 cookies.txt 内容"
                )
            raise error_type(
                "YouTube 已触发限流或机器人验证。请换用稳定的网络出口，"
                "再选择自动读取 Google Chrome，或直接粘贴从已登录 "
                "YouTube 会话导出的 cookies.txt 内容"
            )
        raise RuntimeError(f"{label}失败: {_summarize_yt_dlp_error(lines)}")

    def execute(
        args: list[str], label: str, command_prefix: list[str] | None = None,
    ) -> None:
        """Run yt-dlp with streaming stdout/stderr, emitting each line."""
        ok, lines = _run_capture(args, label, command_prefix)
        if ok:
            return
        if allow_missing_subtitles and "--write-auto-subs" in args:
            if emit:
                emit(
                    f"YouTube {_language_label(source_language)}字幕不可用；"
                    "将使用本地 Whisper"
                )
            return
        _raise_failure(label, lines)

    def _download_video_with_fallback(max_height: int | None) -> None:
        """Try the quality strategies in order, reacting to the failure kind.

        三类动作：格式不可用 → 降级到单一流；会话不匹配 → 摘掉 Cookie 改用
        匿名重试；yt-dlp 合并崩溃 → 改用 ffmpeg 本地合并。其余失败类型维持
        原样立即抛出，不额外拖延，也不做无意义的盲重试。
        """
        strategies = _build_quality_strategies(video_quality)
        max_attempts = 3
        attempts = 0
        dropped_cookies = False
        last_label = "视频下载"
        last_lines: list[str] = []

        for index, strategy in enumerate(strategies):
            while attempts < max_attempts:
                attempts += 1
                current_prefix = prefix
                if dropped_cookies and "--cookies" in current_prefix:
                    # 只改内存副本，绝不触碰用户磁盘上的 Cookie 文件。
                    current_prefix = list(current_prefix)
                    position = current_prefix.index("--cookies")
                    del current_prefix[position:position + 2]

                args = ["-f", strategy["format"]] + section_args(scope)
                # yt-dlp applies ffmpeg_i before every remote input. Its own
                # socket timeout does not bound the external FFmpeg reader.
                args += ['--downloader-args','ffmpeg_i:-rw_timeout 30000000']
                if strategy["merge_output_format"]:
                    args += [
                        "--merge-output-format",
                        strategy["merge_output_format"],
                    ]
                args += ["-o", str(output / f"{video_id}.%(ext)s"), url]

                if index == 0:
                    label = (
                        f"正在下载视频（{video_quality}p 上限）"
                        if max_height is not None
                        else "正在下载视频（最高可用清晰度）"
                    )
                else:
                    label = f"正在下载视频（{strategy['label']}）"

                ok, lines = _run_capture(args, label, current_prefix, monitor_media=True)
                last_label, last_lines = label, lines
                if ok:
                    return

                kind = _classify_download_failure("\n".join(lines[-10:]))

                if (
                    kind == FAILURE_MERGE_CRASH
                    and _merge_with_ffmpeg(output, video_id, cancel_check=cancel_check,
                                           storage_check=storage_check)
                ):
                    if emit:
                        emit("yt-dlp 合并异常，已改用 ffmpeg 本地合并完成")
                    return

                if kind == FAILURE_FORMAT and index + 1 < len(strategies):
                    if emit:
                        emit(
                            "当前清晰度不可用，已自动降级重试"
                            f"（{strategies[index + 1]['label']}）"
                        )
                    break

                if (
                    kind == FAILURE_SESSION_RELOAD
                    and "--cookies" in prefix
                    and not dropped_cookies
                ):
                    dropped_cookies = True
                    if emit:
                        emit("YouTube 会话不匹配，已改用匿名方式重试")
                    continue

                _raise_failure(label, lines)

        _raise_failure(last_label, last_lines)

    if scope["clip_enabled"]:
        metadata = storage_metadata
        if metadata is None:
            ok, lines = _run_capture(["--skip-download", "--dump-single-json", url], "正在验证视频剪切范围", capture_metadata=True)
            if not ok:
                _raise_failure("范围时长预检", lines)
            for line in reversed(lines):
                try:
                    value = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(value, dict):
                    metadata = value
                    break
        scope = resolve_range(scope, (metadata or {}).get("duration"))
        storage_metadata = metadata
        scope_path = output / "clip-scope.json"
        scope_path.write_text(json.dumps(scope, ensure_ascii=False, indent=2), encoding="utf-8")
        artifacts["clip_scope"] = str(scope_path)
        if emit:
            emit("只处理选定范围；精确切点可能需要重编码")

    # --- Declared-language subtitles ---
    def _download_source_subtitles():
        if download_subtitles:
            language_selector = _subtitle_language_selector(source_language)
            execute(
                [
                    "--write-subs", "--write-auto-subs", "--sub-lang", language_selector,
                    "--sub-format", "vtt",
                    "--skip-download",
                    "-o", str(output / f"{video_id}.%(ext)s"),
                    url,
                ],
                f"正在下载{_language_label(source_language)}字幕",
            )
            subtitle = _pick_source_subtitle(
                output, video_id, source_language,
            ) or output / f"{video_id}.{source_language}.vtt"
            if not subtitle.exists() or subtitle.stat().st_size == 0:
                if allow_missing_subtitles:
                    return artifacts
                raise RuntimeError(
                    f"没有找到 YouTube {_language_label(source_language)}字幕"
                )
            if subtitle.suffix.casefold() == ".vtt":
                converted_subtitle = subtitle.with_suffix(".srt")
                convert_webvtt_to_srt(subtitle, converted_subtitle)
                subtitle = converted_subtitle
            # 去重：--write-subs + --write-auto-subs 会同时落盘手动版与
            # 自动版（如 xxx.ja.srt 与 xxx.ja-orig.srt，内容常常完全相同）。
            # 只保留选中的那份，其余同语言变体删除，避免任务目录里出现重复文件。
            _dedupe_subtitle_variants(output, video_id, source_language, subtitle)
            cleaned_subtitle = output / f"{video_id}.{source_language}.cleaned.srt"
            prepare_youtube_subtitles(subtitle, cleaned_subtitle, source_language)
            if source_language == "en":
                selected_track = subtitle.stem.removeprefix(video_id + '.')
                if not re.fullmatch(r'en(?:-[A-Za-z0-9]+)*', selected_track):
                    raise ValueError('选中的英语字幕轨名称无效；已保留原文件，请新建任务')
                # A second subtitle-only request retains this selected track's
                # supplied segment offsets. Never compare a manual track to ASR.
                # Failed optional acquisition is reported and never substitutes ASR.
                ok, _ = _run_capture([
                    "--write-subs", "--write-auto-subs", "--sub-lang", selected_track,
                    "--sub-format", "json3", "--skip-download",
                    "-o", str(output / f"{video_id}.%(ext)s"), url,
                ], "正在获取原始英语词级字幕")
                original = subtitle.with_suffix('.json3')
                report_path = output / "source-preflight.json"
                from web.job_storage import atomic_json
                if original.is_file() and original.stat().st_size:
                    from pipeline.source_preflight import preflight_english_source
                    try:
                        report = preflight_english_source(
                            original, cleaned_subtitle,
                            output / f"{video_id}.en.preflight.srt", report_path,
                            source_tracks=[p for p in output.glob(f"{video_id}.en*")
                                           if p.suffix in {".srt", ".vtt", ".json3"}],
                        )
                    except (ValueError, KeyError, TypeError) as error:
                        report = {"status": "review_required", "reason": "original_track_invalid",
                                  "error_type": type(error).__name__}
                    if report["status"] == "ready":
                        cleaned_subtitle = Path(report["selected_source"])
                    if report.get("word_bindings"):
                        artifacts["source_word_bindings"] = report["word_bindings"]
                    artifacts["youtube_en_json3"] = str(original)
                else:
                    report = {"status": "ready_without_word_timing",
                        "reason": "original_word_track_missing", "download_succeeded": ok,
                        "coverage_verification": "unavailable",
                        "warning": "原始词级字幕不可用；继续使用现有字幕，未验证短句完整覆盖",
                        "selected_source": str(cleaned_subtitle), "restored_event_count": 0}
                report.update(selected_track=selected_track,
                    timing_track=original.name if original.is_file() else None,
                    track_pairing='same_selected_track_v1',
                    timing_granularity='provided_segments_not_guaranteed_individual_words')
                atomic_json(report_path, report)
                artifacts["source_preflight_report"] = str(report_path)
            if not cleaned_subtitle.exists() or cleaned_subtitle.stat().st_size == 0:
                if allow_missing_subtitles:
                    artifacts[f"youtube_{source_language}_raw"] = str(subtitle)
                    return artifacts
                raise RuntimeError(
                    f"YouTube {_language_label(source_language)}字幕清洗后没有可用内容"
                )
            artifacts[f"youtube_{source_language}_raw"] = str(subtitle)
            artifacts[f"youtube_{source_language}"] = str(cleaned_subtitle)
            artifacts["youtube_source"] = str(cleaned_subtitle)
            if scope["clip_enabled"]:
                ranged = output / f"{video_id}.{source_language}.range.srt"
                write_range_srt(
                    cleaned_subtitle, ranged, scope,
                    require_cues=not allow_missing_subtitles,
                    word_bindings_path=artifacts.get("source_word_bindings"),
                )
                artifacts["youtube_source_full"] = str(cleaned_subtitle)
                artifacts[f"youtube_{source_language}_full"] = str(cleaned_subtitle)
                artifacts["youtube_source"] = str(ranged)
                artifacts[f"youtube_{source_language}"] = str(ranged)
                audit = boundary_audit_path(ranged)
                if audit.is_file():
                    artifacts["source_boundary_audit"] = str(audit)
            if source_language == "en":
                artifacts["youtube_en_raw"] = str(subtitle)
                artifacts["youtube_en"] = artifacts["youtube_source"]

    _download_source_subtitles()

    # --- Video ---
    if download_video:
        if cancel_check and cancel_check():
            raise PipelineCancelled("任务已取消")
        metadata = storage_metadata
        if metadata is None and probe_storage_metadata:
            strategy = _build_quality_strategies(video_quality)[0]
            ok, lines = _run_capture(
                ["--skip-download", "--dump-single-json", "-f", strategy["format"], url],
                "正在预检视频下载与合并空间", capture_metadata=True,
            )
            if not ok and lines == [_METADATA_SIGNIN_HINT]:
                _raise_failure('视频空间元数据预检', lines)
            if ok:
                for line in reversed(lines):
                    try:
                        info = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if isinstance(info, dict):
                        metadata = info
                        break
        max_height = VIDEO_QUALITY_HEIGHTS[video_quality]
        fast_sources = None
        ffmpeg = ffprobe = None
        output_budget = 10 * 1024**3
        if scope["clip_enabled"] and metadata:
            from web.range_media import select_http_mp4_sources
            ffmpeg = _installed_tool("ffmpeg", output)
            ffprobe = _installed_tool("ffprobe", output)
            if ffmpeg and ffprobe:
                fast_sources = select_http_mp4_sources(metadata, max_height)
        estimate = estimate_download_storage(metadata)
        if scope["clip_enabled"] and estimate.media_bytes is not None:
            ratio = (scope["clip_end_ms"]-scope["clip_start_ms"])/scope["source_duration_ms"]
            selected = max(1, round(estimate.media_bytes*ratio*1.1))
            estimate = StorageEstimate("download", selected, selected*2, "range_estimate")
        if fast_sources:
            ratio = (scope["clip_end_ms"]-scope["clip_start_ms"])/scope["source_duration_ms"]
            selected = sum(source.filesize for source in fast_sources.values()) * ratio
            if prepare_for_burn:
                from web.range_media import PREPARE_PREROLL_BUDGET_SECONDS
                # Stream copy keeps keyframe preroll and a small tail. Short
                # selections cannot use the exact-transcode duration budget.
                rate = sum(source.filesize for source in fast_sources.values()) / (scope['source_duration_ms']/1000)
                selected += rate * (min(scope['clip_start_ms']/1000,
                    PREPARE_PREROLL_BUDGET_SECONDS) + .3)
            # RAM relay stores no on-disk source/merge duplicate. This hard
            # output cap is also passed to FFmpeg and duration is verified.
            output_budget = min(output_budget, max(1024**2, round(selected * 1.5)))
            estimate = StorageEstimate("download", round(selected), output_budget + 8 * 1024**2, "range_ram_estimate")
        if storage_check:
            storage_check(estimate)
        else:
            check_storage(estimate, output)
        if emit:
            if estimate.additional_bytes is None:
                emit("视频体积或码率未知，无法精确预估峰值；运行时空间守卫继续生效")
            else:
                emit(f"预计下载与合并额外峰值约 {estimate.additional_bytes / 1024**3:.1f} GiB；此值为估算")
        range_result = None
        if fast_sources:
            from web.range_media import try_download_range_clip
            if ffmpeg and ffprobe:
                if emit:
                    emit("正在准备原压缩片段，成片时精确裁切" if prepare_for_burn
                         else "正在下载并精确裁切所选片段")
                range_result = _try_range_with_fallback(
                    metadata, output / (f"{video_id}.prepared-{uuid.uuid4().hex}.mp4" if prepare_for_burn else f"{video_id}.mp4"),
                    scope["clip_start_ms"] / 1000, scope["clip_end_ms"] / 1000,
                    max_height=max_height, proxy=proxy, ffmpeg_path=ffmpeg,
                    ffprobe_path=ffprobe, cancel_check=cancel_check, on_progress=emit,
                    # The initial peak estimate includes future output. Runtime
                    # samples check actual usage, without charging that output
                    # a second time as it grows.
                    storage_guard=(lambda: storage_check(StorageEstimate("download", 0, 0, "runtime"))) if storage_check
                        else (lambda: check_storage(StorageEstimate("download", 0, 0, "runtime"), output)),
                    max_transfer_bytes=20 * 1024**3,
                    max_output_bytes=output_budget,
                    **({'prepare_for_burn': True} if prepare_for_burn else {}),
                    fallback_receipt=output / "range-fallback.json", emit=emit,
                )
                if (output / "range-fallback.json").is_file():
                    artifacts["range_fallback_report"] = str(output / "range-fallback.json")
                if range_result is not None:
                    receipt = range_result.video_path.with_name(range_result.video_path.name + ".range-media.json")
                    if receipt.is_file():
                        artifacts["range_media_metrics"] = str(receipt)
        if range_result is None:
            _download_video_with_fallback(max_height)
        # 降级路径可能产出 webm/mkv 等容器，按后缀定位而不是写死 .mp4。
        prepared = range_result is not None and range_result.safe_metrics.get('kind') == 'compressed-range-v1'
        video = range_result.video_path if prepared else _pick_video_file(output, video_id)
        if video is None:
            raise RuntimeError("视频下载后文件为空")
        if prepared:
            artifacts['prepared_video'] = str(video)
            artifacts['prepared_video_range'] = str(video.with_name(video.name + '.range-media.json'))
        else:
            artifacts["video"] = str(video)
        metadata_path = output / f"{video_id}.info.json"
        # yt-dlp metadata includes signed CDN URLs and request headers. Persist
        # only display fields; the transport dictionary stays in memory.
        if metadata:
            safe_metadata = {key: metadata[key] for key in
                ("id", "title", "channel", "uploader", "duration", "width", "height", "fps")
                if isinstance(metadata.get(key), (str, int, float))
                and not isinstance(metadata.get(key), bool)}
            metadata_path.write_text(json.dumps(safe_metadata, ensure_ascii=False, indent=2), encoding="utf-8")
            artifacts["metadata_json"] = str(metadata_path)

    # --- Thumbnail ---
    if download_thumbnail and not (download_video or download_subtitles):
        # Explicit cover-only requests deliver the requested file synchronously.
        execute(
            [
                "--write-thumbnail",
                "--skip-download",
                "-o", str(output / f"{video_id}.%(ext)s"),
                url,
            ],
            "正在下载封面",
        )
    if download_thumbnail:
        thumbnail = _pick_thumbnail(output, video_id)
        if thumbnail:
            artifacts["thumbnail"] = artifacts["youtube_thumbnail"] = str(thumbnail)
        elif download_video or download_subtitles:
            request_cover(url, output, proxy)

    return artifacts

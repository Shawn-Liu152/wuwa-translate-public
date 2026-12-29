"""
Whisper 语音识别脚本 — 接入鸣潮字幕翻译管道

功能：
1. 用 faster-whisper (GPU) 识别视频/音频生成 SRT 字幕
2. 支持注入鸣潮术语 prompt 提高专有名词识别率
3. VAD 过滤静音段加速识别
4. 识别完成后可直接接入翻译管道

使用方式：
    python scripts/whisper_transcribe.py <video_or_audio> [-o output.srt] [--model medium] [--language en]

示例：
    python scripts/whisper_transcribe.py download/k2qMx9P8vBk.mp4 -o download/k2qMx9P8vBk.en.srt
    python scripts/whisper_transcribe.py download/k2qMx9P8vBk.mp4 --model large-v3 --language en
"""
import argparse
import math
import tempfile
import json
import os
import sys
import time
import logging
import subprocess
from pathlib import Path

# 添加项目根目录
PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
sys.path.insert(0, PROJECT_ROOT)

# --- CUDA DLL 路径设置（faster-whisper GPU 必需）---
# CTranslate2 在 Windows 上通过进程 PATH 延迟加载 cuDNN/cuBLAS。仅调用
# os.add_dll_directory 对它并不可靠，因此同时更新 PATH，并保留目录句柄。
_DLL_DIRECTORY_HANDLES = []


def _safe_is_dir(path: Path) -> bool:
    """Treat protected optional runtime folders as unavailable."""
    try:
        return path.is_dir()
    except OSError:
        return False


def _configure_nvidia_dll_paths(search_roots=None) -> list[str]:
    if search_roots is None:
        roots = [Path(value) for value in sys.path if value]
        local_roots = [Path.home() / "AppData" / "Local"] if sys.platform == "win32" else []
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if local_app_data:
            local_roots.insert(0, Path(local_app_data))
        for local_root in local_roots:
            python_root = local_root / "Programs" / "Python"
            if _safe_is_dir(python_root):
                try:
                    roots.extend(python_root.glob("Python*/Lib/site-packages"))
                except OSError:
                    pass
    else:
        roots = [Path(value) for value in search_roots]

    discovered = []
    seen = set()
    for root in roots:
        nvidia_root = root if root.name.casefold() == "nvidia" else root / "nvidia"
        for package in ("cudnn", "cublas", "cuda_runtime"):
            dll_dir = nvidia_root / package / "bin"
            if not _safe_is_dir(dll_dir):
                continue
            key = os.path.normcase(str(dll_dir.resolve()))
            if key in seen:
                continue
            seen.add(key)
            discovered.append(str(dll_dir))

    if discovered:
        current = os.environ.get("PATH", "")
        os.environ["PATH"] = os.pathsep.join(
            discovered + ([current] if current else [])
        )
        add_directory = getattr(os, "add_dll_directory", None)
        if add_directory is not None:
            for dll_dir in discovered:
                try:
                    _DLL_DIRECTORY_HANDLES.append(add_directory(dll_dir))
                except OSError:
                    pass
    return discovered


_NVIDIA_DLL_PATHS = _configure_nvidia_dll_paths()


def _preflight_cuda_runtime() -> list[str]:
    """Fail before native inference if this process cannot load CUDA libraries.

    Directory discovery stays bounded to installed Python site directories.
    Loading the ops library before CTranslate2 matches its delayed-load seam.
    This never starts CPU transcription or changes the system environment.
    """
    if sys.platform != "win32":
        return []
    import ctypes

    required = ("cudnn_ops64_9.dll", "cublas64_12.dll", "cublasLt64_12.dll")
    loaded = []
    for name in required:
        candidates = [Path(folder) / name for folder in _NVIDIA_DLL_PATHS]
        candidate = next((path for path in candidates if path.is_file()), None)
        try:
            ctypes.WinDLL(str(candidate) if candidate else name)
        except OSError as exc:
            raise RuntimeError(
                "Whisper GPU依赖预检失败：无法加载 " + name +
                "。请安装兼容的 NVIDIA CUDA 12 cuBLAS / cuDNN 9，"
                "然后重新启动工作台。当前任务已停止语音识别。"
            ) from exc
        loaded.append(str(candidate) if candidate else name)
    return loaded

from pipeline.parser.srt_parser import Subtitle, save_srt, timestamp_to_ms

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S')
log = logging.getLogger(__name__)

# 鸣潮术语 prompt（提高 Whisper 识别专有名词的准确率）
WUWA_PROMPT = (
    "Wuthering Waves, Rover, Changli, Scar, Encore, Camelia, Mornye, "
    "Jinhsi, Yuanwu, Sanhua, Lingyang, Jianxin, Calcharo, Verina, "
    "Baizhi, Danjin, Mortefi, Aalto, Chixia, Taoqi, Yangyang, "
    "Lament, Tacet, Waveworn, Sonata, Echo, Resonator, Tower of Adversity, "
    "C6, S6, broken, aura farms, sentinel, Irelia, League of Legends, "
    "sentry core, sword formations, screenshots, main character, "
    "Cantarella, Phrolova, Geshu Lin, Cartethyia, Zani, Brant, Roccia, "
    "Fleurdelys, Imperator, Sentinel Jue, Threnodian, Tacet Discord, "
    "Resonance Liberation, Forte Circuit, Intro Skill, Outro Skill, "
    "What the fuck, Holy shit, damn, let's go, bro"
)

# 日语初始提示词只提供已确认的游戏术语与角色名，避免把英语提示词当作
# 日语识别上下文。它不是翻译词典，也不改变输出语言。
WUWA_JA_PROMPT = (
    "鳴潮、漂泊者、長離、カルテジア、フィービー、フローヴァ、"
    "ザニ、ブラント、ロココ、今汐、忌炎、散華、秧秧、吟霖、"
    "共鳴者、音骸、共鳴解放、共鳴スキル、変奏スキル、終奏スキル、"
    "逆境深塔、ソナタ効果"
)

WUWA_KO_PROMPT = (
    "명조, 방랑자, 카르테시아, 피비, 프롤로바, 자니, 브란트, 로코코, "
    "금희, 기염, 산화, 양양, 음림, 공명자, 에코, 공명 해방, 공명 스킬, "
    "변주 스킬, 반주 스킬, 역경의 탑"
)


def initial_prompt_for_language(language: str) -> str | None:
    language = str(language or "").strip().lower()
    if language == "ja":
        return WUWA_JA_PROMPT
    if language == "ko":
        return WUWA_KO_PROMPT
    if language == "en":
        return WUWA_PROMPT
    return None


def format_timestamp(seconds: float) -> str:
    """将秒数转换为 SRT 时间戳格式 HH:MM:SS,mmm"""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds % 1) * 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _remove_extracted(path: str) -> None:
    try:
        target = Path(path)
        target.unlink(missing_ok=True)
        target.parent.rmdir()
    except OSError:
        log.warning("临时音频清理失败（不影响转写结果）")


def extract_audio(video_path: str, output_path: str = None) -> str:
    """Extract mono PCM. The caller owns the temporary WAV on success."""
    temporary = output_path is None
    if temporary:
        output_path = str(Path(tempfile.mkdtemp(prefix="whisper-")) / "audio.wav")
    completed = False
    try:
        result = subprocess.run([
            "ffmpeg", "-n", "-i", video_path, "-vn", "-ac", "1",
            "-ar", "16000", "-c:a", "pcm_s16le", output_path,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            log.warning("音频提取失败，改用原媒体，退出码 %d", result.returncode)
            return video_path
        log.info("音频提取完成 (16kHz, mono, WAV)")
        completed = True
        return output_path
    finally:
        if temporary and not completed:
            _remove_extracted(output_path)


def _vad_tree_digest(root: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    for file in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if file.is_file() and "__pycache__" not in file.parts:
            digest.update(file.relative_to(root).as_posix().encode("utf8") + b"\\0")
            digest.update(hashlib.sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def _select_vad_runtime() -> bool:
    """Use the verified CPU build only inside the portable Whisper process."""
    if sys.version_info[:2] != (3, 12):
        return True
    root = Path(PROJECT_ROOT) / ".runtime_deps" / "vad-1.20.1"
    if not root.exists():
        return True
    package = root / "onnxruntime"
    try:
        if (_vad_tree_digest(package) != "a53092c24fba14783200323bf02bfdd92df42206638d6c4347eced5bcc6f386e"
                or any(p != package for p in root.iterdir())):
            return False
    except OSError:
        return False
    loaded = sys.modules.get("onnxruntime")
    if loaded is not None:
        return getattr(loaded, "__file__", None) == str(package / "__init__.py")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return True


def _pinned_vad_options(language: str, *, retry: bool = False) -> dict | None:
    """Keep low-volume dialogue and word boundaries on mixed JA/KO tracks."""
    root = Path(PROJECT_ROOT) / ".runtime_deps" / "vad-1.20.1"
    if (sys.platform != "win32" or sys.version_info[:2] != (3, 12)
            or language not in ("ja", "ko") or str(root) not in sys.path):
        return None
    return dict(threshold=0.03 if retry else 0.05,
                speech_pad_ms=600 if retry else 500,
                min_silence_duration_ms=2200 if retry else 1800)


def _portable_vad_installed() -> bool:
    return (sys.platform == "win32" and sys.version_info[:2] == (3, 12)
            and (Path(PROJECT_ROOT) / ".runtime_deps" / "vad-1.20.1").is_dir())


_EN_NON_TERMINAL_ABBREVS = frozenset({
    "mr.", "mrs.", "ms.", "mx.", "dr.", "prof.", "st.", "sr.", "jr.",
    "rev.", "gen.", "col.", "lt.", "sgt.", "capt.", "no.", "vs.", "etc.",
})
_JA_BOUND_PREFIXES = frozenset({"お", "ご"})
_CLAUSE_BREAK_PUNCT = (",", "，", "、", ";", "；")
_ATTACH_NO_SPACE_PREFIX = ("-", "'", "’", ",", ".", "!", "?", ";", ":", ")", "]", "…")


def _is_attached_subword(word) -> bool:
    raw = getattr(word, "word", "") or ""
    return bool(raw and not raw[0].isspace() and raw.startswith(_ATTACH_NO_SPACE_PREFIX))


def _join_chunk_words(items: list, language: str) -> str:
    if language == "ja":
        return "".join(w.word.strip() for w in items).strip()
    parts: list[str] = []
    for w in items:
        raw = getattr(w, "word", "") or ""
        token = raw.strip()
        if not token:
            continue
        if parts and not raw[:1].isspace() and token.startswith(_ATTACH_NO_SPACE_PREFIX):
            parts[-1] += token
        else:
            parts.append(token)
    return " ".join(parts).strip()


def _word_prob(word) -> float | None:
    value = getattr(word, "probability", None)
    if value is None:
        return None
    try:
        prob = float(value)
    except (TypeError, ValueError):
        return None
    return prob if math.isfinite(prob) else None


def _is_non_terminal_period(word_text: str, language: str) -> bool:
    if language != "en" or not word_text.endswith("."):
        return False
    stripped = word_text.lstrip("\"'“‘([{").casefold()
    return stripped in _EN_NON_TERMINAL_ABBREVS


def _should_keep_ja_prefix(chunk: list, pause: float, language: str) -> bool:
    """Keep a single-character Japanese prefix or chime-shifted kana with its word."""
    if language != "ja" or len(chunk) != 1:
        return False
    token = chunk[0].word.strip()
    if len(token) != 1 or token in ("。", "！", "？", "!", "?", "…"):
        return False
    if token in _JA_BOUND_PREFIXES:
        return True
    prob = _word_prob(chunk[0])
    is_kana = ("\u3040" <= token <= "\u30ff")
    return bool(is_kana and prob is not None and prob < 0.35 and pause < 2.5)


def _utterance_tail_end(timed_words: list, start_idx: int, language: str) -> float:
    """Return the end timestamp of the current utterance run starting at start_idx."""
    prev_end = timed_words[start_idx].end
    for idx in range(start_idx, len(timed_words)):
        w = timed_words[idx]
        if idx > start_idx and (w.start - prev_end) >= 0.75:
            return prev_end
        prev_end = w.end
        wt = w.word.strip()
        if (wt.endswith((".", "!", "?", "。", "！", "？", "…"))
                and not _is_non_terminal_period(wt, language)):
            return prev_end
    return prev_end


def _clause_split_index(chunk: list, chunk_start: float,
                        tail_end: float | None = None) -> int | None:
    """Return index after the latest clause comma/semicolon >= 1.8s into the chunk."""
    best = None
    for idx in range(len(chunk) - 1):
        token = chunk[idx].word.strip()
        if not token.endswith(_CLAUSE_BREAK_PUNCT) or (chunk[idx].end - chunk_start) < 1.8:
            continue
        prev_base = token.rstrip(",，、;；").casefold()
        next_base = chunk[idx + 1].word.strip().rstrip(",，、;；.!?:。！？：").casefold()
        if prev_base and prev_base == next_base:
            continue
        if tail_end is not None and (tail_end - chunk[idx + 1].start) > 6.0:
            continue
        best = idx + 1
    return best


def _chunk_confidence_entry(subtitle: Subtitle, seg, words: list) -> dict:
    avg_logprob = getattr(seg, "avg_logprob", None)
    no_speech_prob = getattr(seg, "no_speech_prob", None)
    compression_ratio = getattr(seg, "compression_ratio", None)
    probs = [p for p in (_word_prob(w) for w in words) if p is not None]
    min_wp = round(min(probs), 4) if probs else None
    mean_wp = round(sum(probs) / len(probs), 4) if probs else None
    non_init = probs[1:] if len(probs) > 1 else probs
    non_init_min = round(min(non_init), 4) if non_init else None
    consec = 0
    best_consec = 0
    for p in non_init:
        if p < 0.40:
            consec += 1
            if consec > best_consec:
                best_consec = consec
        else:
            consec = 0
    low_words = [
        [w.word.strip(), round(p, 3)]
        for w, p in ((w, _word_prob(w)) for w in words)
        if p is not None and p < 0.45 and w.word.strip()
    ][:8]
    return {
        "id": subtitle.id,
        "start": subtitle.start,
        "end": subtitle.end,
        "text": subtitle.text,
        "avg_logprob": round(float(avg_logprob), 4) if avg_logprob is not None else None,
        "no_speech_prob": round(float(no_speech_prob), 4) if no_speech_prob is not None else None,
        "compression_ratio": round(float(compression_ratio), 4) if compression_ratio is not None else None,
        "min_word_prob": min_wp,
        "mean_word_prob": mean_wp,
        "non_initial_min_prob": non_init_min,
        "consecutive_low_words": best_consec,
        "low_prob_words": low_words,
    }


def _merge_confidence_entries(entries: list[dict], subtitle: Subtitle) -> dict:
    def _min_of(key):
        vals = [e[key] for e in entries if e.get(key) is not None]
        return min(vals) if vals else None

    def _max_of(key):
        vals = [e[key] for e in entries if e.get(key) is not None]
        return max(vals) if vals else None

    low_words = []
    for e in entries:
        low_words.extend(e.get("low_prob_words") or [])
    return {
        "id": subtitle.id,
        "start": subtitle.start,
        "end": subtitle.end,
        "text": subtitle.text,
        "avg_logprob": _min_of("avg_logprob"),
        "no_speech_prob": _max_of("no_speech_prob"),
        "compression_ratio": _max_of("compression_ratio"),
        "min_word_prob": _min_of("min_word_prob"),
        "mean_word_prob": _min_of("mean_word_prob"),
        "non_initial_min_prob": _min_of("non_initial_min_prob"),
        "consecutive_low_words": max((int(e.get("consecutive_low_words") or 0) for e in entries), default=0),
        "low_prob_words": low_words[:8],
        **next(({k: e[k] for k in ("window_review", "alternative") if k in e}
                for e in entries if e.get("window_review")), {}),
    }


def _save_confidence_json(path: str, language: str, entries: list[dict]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"schema_version": 1, "language": language, "cues": entries},
        ensure_ascii=False, indent=2,
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _join_zero_duration(
    rows: list,
    language: str,
    confidence_rows: list[dict] | None = None,
    *,
    strict_vad: bool = True,
):
    """Keep text at a shared boundary without inventing extra speaking time.

    Under pinned VAD mode (strict_vad=True), isolated zero-duration cues raise
    ValueError so the caller can fall back. Under non-VAD mode (strict_vad=False),
    adjacent boundary cues merge cleanly and any truly isolated zero-duration cue
    receives a minimal non-overlapping positive duration (<= 100ms) so Whisper
    never emits an invalid SRT cue (end <= start).
    """
    joined = []
    joined_meta = [] if confidence_rows is not None else None
    prefix = []
    prefix_meta = []
    boundary = None
    sep = "" if language == "ja" else " "

    def _flush_isolated_prefix(next_start_ms: int | None) -> None:
        if not prefix or boundary is None:
            return
        min_end = boundary + 100
        if next_start_ms is not None and next_start_ms > boundary:
            min_end = min(min_end, next_start_ms)
        if min_end <= boundary:
            min_end = boundary + 1
        iso_sub = Subtitle(
            len(joined) + 1,
            format_timestamp(boundary / 1000.0),
            format_timestamp(min_end / 1000.0),
            sep.join(prefix),
        )
        joined.append(iso_sub)
        if joined_meta is not None:
            joined_meta.append(
                _merge_confidence_entries(prefix_meta, iso_sub) if prefix_meta else {}
            )
        prefix.clear()
        prefix_meta.clear()

    for idx, row in enumerate(rows):
        meta = confidence_rows[idx] if confidence_rows is not None and idx < len(confidence_rows) else None
        start, end = timestamp_to_ms(row.start), timestamp_to_ms(row.end)
        if end < start:
            if strict_vad:
                raise ValueError("VAD 时间戳无效，请关闭 VAD 重新识别")
            end = start
        if prefix and start != boundary:
            if strict_vad:
                raise ValueError("VAD 时间戳无效，请关闭 VAD 重新识别")
            _flush_isolated_prefix(start)
        if start == end:
            if joined and timestamp_to_ms(joined[-1].end) == start:
                last = joined[-1]
                merged_sub = Subtitle(last.id, last.start, last.end, last.text + sep + row.text)
                joined[-1] = merged_sub
                if joined_meta is not None and meta is not None:
                    joined_meta[-1] = _merge_confidence_entries([joined_meta[-1], meta], merged_sub)
            else:
                prefix.append(row.text)
                if meta is not None:
                    prefix_meta.append(meta)
                boundary = start
            continue
        merged_sub = Subtitle(len(joined) + 1, row.start, row.end, sep.join(prefix + [row.text]))
        joined.append(merged_sub)
        if joined_meta is not None:
            group = prefix_meta + ([meta] if meta is not None else [])
            joined_meta.append(
                _merge_confidence_entries(group, merged_sub) if group else {}
            )
        prefix.clear()
        prefix_meta.clear()
    if prefix:
        if strict_vad:
            raise ValueError("VAD 存在孤立零时长字幕，请关闭 VAD 重新识别")
        _flush_isolated_prefix(None)
    if confidence_rows is not None:
        return joined, joined_meta
    return joined


def _vad_import_safe() -> bool:
    """Isolate a Windows access violation that bypasses Python's VAD retry."""
    # Mirror the actual runtime search path (including the portable dependencies).
    # Only paths cross stdin. The short-lived probe never loads media or a model.
    try:
        probe = subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-c",
             "import json,sys;sys.path[:]=json.load(sys.stdin);import onnxruntime"],
            input=json.dumps([p for p in sys.path if isinstance(p, str)]).encode("ascii"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("无法完成 VAD 运行库预检") from exc
    # Ordinary Python import errors still use the existing exception handler.
    return (probe.returncode & 0xFFFFFFFF) != 0xC0000005


def _load_whisper_model(whisper_model_cls, model_size: str, compute_type: str):
    """Load Whisper from local HF cache first to avoid online ETag stalls.

    Falls back cleanly to remote download when uncached, to plain kwargs for
    test stubs, and from uncached 'turbo' to locally cached 'large-v3' offline.
    """
    try:
        return whisper_model_cls(
            model_size, device="cuda", compute_type=compute_type, local_files_only=True,
        )
    except TypeError:
        return whisper_model_cls(model_size, device="cuda", compute_type=compute_type)
    except Exception as local_err:
        if os.path.isdir(str(model_size)):
            raise
        log.info("本地缓存未命中模型 %s，尝试在线获取...", model_size)
        try:
            return whisper_model_cls(model_size, device="cuda", compute_type=compute_type)
        except Exception as remote_err:
            if str(model_size).strip().lower() in {"turbo", "large-v3-turbo"}:
                try:
                    log.warning(
                        "模型 %s 在线获取失败，自动回退至本地已缓存的 large-v3",
                        model_size,
                    )
                    return whisper_model_cls(
                        "large-v3", device="cuda", compute_type=compute_type, local_files_only=True,
                    )
                except Exception:
                    pass
            raise remote_err from local_err


def _verified_expansion(original, rows, duration):
    """Require full prefix preservation and independently timed speech."""
    def plain(text):
        return "".join(c for c in text.casefold() if c.isalnum())

    prefix = plain(original)
    if len(prefix) < 5 or len(rows) < 2:
        return False
    seen = set()
    pieces = []
    last = 0.0
    for row in rows:
        if not (row.avg_logprob >= -.45 and 0 <= row.no_speech_prob < .5):
            return False
        text = plain("".join(w.word for w in row.words or ()))
        if not text or text in seen:
            return False
        seen.add(text)
        pieces.append(text)
        for w in row.words:
            if not (last <= w.start <= w.end <= duration and w.end - w.start <= 3):
                return False
            last = w.end
    full = "".join(pieces)
    return (full.startswith(prefix) and len(full) >= len(prefix) + 8
            and rows[0].words[0].start < 1 and last >= duration - 1)


def _window_decode(model, path, language, beam, start, end):
    """Slice the workbench's 16 kHz PCM, never decode a long recording twice."""
    import wave
    import numpy as np

    with wave.open(str(path), "rb") as stream:
        if (stream.getnchannels(), stream.getframerate(), stream.getsampwidth()) != (1, 16000, 2):
            return []
        stream.setpos(round(start * 16000))
        pcm = stream.readframes(round((end - start) * 16000))
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    rows, _ = model.transcribe(
        samples, language=language, beam_size=beam, vad_filter=False,
        word_timestamps=True, condition_on_previous_text=False, max_new_tokens=192,
        initial_prompt=initial_prompt_for_language(language),
    )
    return list(rows)


def _window_alternative(rows, start):
    """Keep timed alternatives separate from canonical text and paid input."""
    return " ".join(
        f"[{start + row.words[0].start:.2f}–{start + row.words[-1].end:.2f}s] {row.text.strip()}"
        for row in rows
    )


def _gap_evidence(previous, following_start, model, path, language, beam):
    """Keep the known left anchor. Reject short, ambiguous or overlapping additions."""
    left, boundary = previous.words[0].start, previous.words[-1].end
    rows = _window_decode(model, path, language, beam, left, following_start)
    if len(rows) < 3 or not _verified_expansion(previous.text, rows, following_start - left):
        return ""
    anchor = "".join(c for c in previous.text if c.isalnum())
    decoded = "".join(c for c in rows[0].text if c.isalnum())
    if (decoded != anchor or abs(rows[0].end + left - boundary) > .4
            or rows[1].words[0].start + left < boundary
            or any(r.no_speech_prob >= .25 or r.avg_logprob < -.3 for r in rows[1:])):
        return ""
    return _window_alternative(rows[1:], left)


def _checked_segments(segments, model, path, language, beam, enabled):
    """Use the loaded model only on exceptional windows with review metadata."""
    import wave

    previous = recovered_until = None
    attempts = 0
    onset_checked = False
    for seg in segments:
        words = getattr(seg, "words", None)
        if not enabled or not words or any(w.start is None or w.end is None for w in words):
            previous = None
            yield seg, None
            continue
        start, end = float(words[0].start), float(words[-1].end)
        extra = ""
        # A stalled word clock can also skip the next seek interval. Recheck
        # only near a proven failure, never fill ordinary silences indiscriminately.
        if (attempts < 2 and recovered_until is not None and previous is not None
                and 0 <= previous.words[0].start - recovered_until < 30
                and 8 <= start - previous.words[-1].end
                and start - previous.words[0].start <= 29):
            attempts += 1
            try:
                extra = _gap_evidence(previous, start, model, path, language, beam)
            except (OSError, ValueError, EOFError, wave.Error, ImportError, RuntimeError):
                extra = ""
        previous = seg
        span = end - start
        stretched = any(w.end - w.start >= max(8, span * .55) for w in words)
        first_prob = _word_prob(words[0])
        onset = (not onset_checked and language == "en" and 4 <= len(words) <= 8
                 and 0 < span <= 3 and first_prob is not None and 0 <= first_prob < .4
                 and all((_word_prob(w) or 0) >= .9 for w in words[1:]))
        if extra:
            yield seg, {"window_review": "preceding_gap", "alternative": extra}
            continue
        note = {"window_review": "uncertain"} if stretched else None
        if (not stretched and not onset) or attempts >= 2 or not 0 <= start < end <= start + 29:
            yield seg, note
            continue
        attempts += 1
        if not stretched:
            onset_checked = True
        try:
            rows = _window_decode(model, path, language, beam,
                                  start if stretched else max(0, start - 2),
                                  end if stretched else end + 1)
            if stretched and _verified_expansion(seg.text, rows, span):
                yield seg, {"window_review": "stalled", "alternative": _window_alternative(rows, start)}
                recovered_until = end
                continue
            if onset and not stretched and len(rows) == 1:
                def tokens(s):
                    return [w.strip(".,!?").casefold() for w in s.split()]
                first, second = tokens(seg.text), tokens(rows[0].text)
                if (len(first) >= 4 and len(second) >= 4 and first[-3:] == second[-3:]
                        and first[0] != second[0] and rows[0].avg_logprob >= -.5):
                    note = {"window_review": "disputed", "alternative": rows[0].text}
        except (OSError, ValueError, EOFError, wave.Error, ImportError, RuntimeError):
            log.warning("局部声学复检不可用，保留首次听写")
        yield seg, note


def transcribe(audio_path: str,
               model_size: str = "medium",
               language: str = "en",
               output_path: str = None,
               use_vad: bool = True,
               beam_size: int = 3,
               compute_type: str = "float16",
               vad_min_coverage: float = 0.015,
               _vad_retry: bool = False,
               _vad_parameters: dict = None,
               _model=None,
               confidence_output: str = None,
               _confidence_sink: list = None,
               verify_windows: bool = False) -> list:
    """
    用 faster-whisper 识别音频，生成字幕列表。

    Args:
        audio_path: 音频/视频文件路径
        model_size: 模型大小 (tiny/base/small/medium/large-v3)
        language: 语言代码 (en/zh/ja...)
        output_path: 输出 SRT 文件路径
        use_vad: 是否启用 VAD 静音过滤
        beam_size: 搜索宽度（越小越快）
        compute_type: 计算精度 (int8_float16/float16/float32)

    Returns:
        List[Subtitle]
    """
    if _model is None:
        _preflight_cuda_runtime()
        if use_vad and sys.platform == "win32" and not (_select_vad_runtime() and _vad_import_safe()):
            log.warning("VAD 运行库校验或加载失败，已关闭静音过滤并继续 GPU 识别")
            use_vad = False
    from faster_whisper import WhisperModel

    log.info("=" * 50)
    log.info("Whisper 语音识别")
    log.info(f"  模型: {model_size}")
    log.info(f"  语言: {language}")
    log.info(f"  VAD: {'开启' if use_vad else '关闭'}")
    log.info(f"  beam_size: {beam_size}")
    log.info(f"  compute_type: {compute_type}")
    log.info("=" * 50)

    # 加载模型
    log.info("[1/3] 加载模型...")
    t0 = time.time()
    model = _model if _model is not None else _load_whisper_model(WhisperModel, model_size, compute_type)
    log.info(f"  模型加载耗时: {time.time()-t0:.1f}s")

    # 识别
    log.info("[2/3] 开始识别...")
    t0 = time.time()

    try:
        segments_iter, info = model.transcribe(
            audio_path,
            language=language,
            beam_size=beam_size,
            vad_filter=use_vad,
            word_timestamps=True,
            condition_on_previous_text=False,
            max_new_tokens=128,
            vad_parameters=(_vad_parameters or _pinned_vad_options(language) or dict(
                min_silence_duration_ms=1000,  # 只切1秒以上的长静音
                speech_pad_ms=100,
                threshold=0.35,  # 降低灵敏度，避免把短停顿当静音
            )),
            initial_prompt=initial_prompt_for_language(language),
        )
    except RuntimeError as error:
        message = str(error).casefold()
        if use_vad and ("onnxruntime" in message or "vad filter" in message):
            log.warning(
                "VAD 组件不可用，已自动关闭 VAD 并重新开始识别"
            )
            return transcribe(
                audio_path=audio_path,
                model_size=model_size,
                language=language,
                output_path=output_path,
                use_vad=False,
                beam_size=beam_size,
                compute_type=compute_type,
                vad_min_coverage=vad_min_coverage,
                _vad_retry=True,
                _model=model,
                confidence_output=confidence_output,
                _confidence_sink=_confidence_sink,
            )
        raise

    # 转换为 Subtitle 列表：使用词级时间戳重新切分，避免 Whisper 长段覆盖静音/游戏台词
    subtitles = []
    confidence_rows = []
    collect_confidence = confidence_output is not None or _confidence_sink is not None
    next_progress = 10
    try:
        for seg, window_note in _checked_segments(
            segments_iter, model, audio_path, language, beam_size, verify_windows and collect_confidence and not use_vad,
        ):
            duration = max(float(getattr(info, "duration", 0) or 0), 0.001)
            progress = min(100, int(float(getattr(seg, "end", 0) or 0) / duration * 100))
            if progress >= next_progress:
                log.info("[2/3] 识别进度: %d%%", progress)
                next_progress = min(100, (progress // 10 + 1) * 10)
            words = getattr(seg, "words", None) or []
            timed_words = [w for w in words if getattr(w, "word", "").strip()
                           and getattr(w, "start", None) is not None
                           and getattr(w, "end", None) is not None]

            if not timed_words:
                text = seg.text.strip()
                if text:
                    sub = Subtitle(
                        id=len(subtitles) + 1,
                        start=format_timestamp(seg.start),
                        end=format_timestamp(seg.end),
                        text=text,
                    )
                    subtitles.append(sub)
                    if collect_confidence:
                        confidence_rows.append(_chunk_confidence_entry(sub, seg, []))
                continue

            chunk = []
            chunk_start = timed_words[0].start
            previous_end = timed_words[0].end

            def flush_chunk(items=None, start_override=None):
                target_items = chunk if items is None else items
                if not target_items:
                    return
                text = _join_chunk_words(target_items, language)
                if text:
                    start_sec = target_items[0].start if start_override is None else start_override
                    end_sec = max(start_sec, target_items[-1].end)
                    sub = Subtitle(
                        id=len(subtitles) + 1,
                        start=format_timestamp(start_sec),
                        end=format_timestamp(end_sec),
                        text=text,
                    )
                    subtitles.append(sub)
                    if collect_confidence:
                        confidence_rows.append({**_chunk_confidence_entry(sub, seg, target_items), **(window_note or {})})

            chunk_start_override = None
            for word_idx, word in enumerate(timed_words):
                if not chunk:
                    chunk_start = word.start
                    chunk_start_override = None
                pause = word.start - previous_end
                word_duration = word.end - chunk_start
                word_text = word.word.strip()
                if chunk and pause >= 0.75:
                    if _should_keep_ja_prefix(chunk, pause, language):
                        first_prob = _word_prob(chunk[0])
                        if first_prob is not None and first_prob < 0.35:
                            clamped = max(chunk[0].start, word.start - 0.30)
                            chunk_start = clamped
                            chunk_start_override = clamped
                    else:
                        flush_chunk(start_override=chunk_start_override)
                        chunk = []
                        chunk_start = word.start
                        chunk_start_override = None
                elif (
                    chunk
                    and word_duration >= 6.0
                    and not _is_attached_subword(word)
                    and chunk[-1].end > (chunk_start_override if chunk_start_override is not None else chunk_start)
                    and not (
                        language == "ja"
                        and len(chunk) == 1
                        and chunk[0].word.strip() in _JA_BOUND_PREFIXES
                    )
                ):
                    tail_end = _utterance_tail_end(timed_words, word_idx, language)
                    split_at = _clause_split_index(chunk, chunk_start, tail_end=tail_end)
                    if split_at is not None:
                        flush_chunk(chunk[:split_at], start_override=chunk_start_override)
                        chunk = chunk[split_at:]
                        chunk_start = chunk[0].start
                        chunk_start_override = None
                    else:
                        flush_chunk(start_override=chunk_start_override)
                        chunk = []
                        chunk_start = word.start
                        chunk_start_override = None
                chunk.append(word)
                previous_end = word.end
                if (word_text.endswith((".", "!", "?", "。", "！", "？", "…"))
                        and not _is_non_terminal_period(word_text, language)):
                    flush_chunk(start_override=chunk_start_override)
                    chunk = []
                    chunk_start_override = None
            flush_chunk(start_override=chunk_start_override)
    except RuntimeError as error:
        message = str(error).casefold()
        if use_vad and ("onnxruntime" in message or "vad filter" in message):
            log.warning(
                "VAD 组件不可用，已自动关闭 VAD 并重新开始识别"
            )
            return transcribe(
                audio_path=audio_path,
                model_size=model_size,
                language=language,
                output_path=output_path,
                use_vad=False,
                beam_size=beam_size,
                compute_type=compute_type,
                vad_min_coverage=vad_min_coverage,
                _vad_retry=True,
                _model=model,
                confidence_output=confidence_output,
                _confidence_sink=_confidence_sink,
            )
        raise

    audio_duration = max(float(getattr(info, "duration", 0) or 0), 0.001)
    speech_seconds = sum(
        max(0, timestamp_to_ms(item.end) - timestamp_to_ms(item.start))
        for item in subtitles
    ) / 1000.0
    coverage = speech_seconds / audio_duration
    if use_vad and not _vad_retry and coverage < max(0.0, vad_min_coverage):
        relaxed_parameters = _pinned_vad_options(language, retry=True) or {
            "min_silence_duration_ms": 600,
            "speech_pad_ms": 160,
            "threshold": 0.25,
        }
        log.warning(
            "VAD 语音覆盖率 %.4f 低于 %.4f，使用宽松参数复检",
            coverage, vad_min_coverage,
        )
        relaxed_confidence = [] if collect_confidence else None
        relaxed = transcribe(
            audio_path=audio_path, model_size=model_size, language=language,
            output_path=None, use_vad=True, beam_size=beam_size,
            compute_type=compute_type, vad_min_coverage=vad_min_coverage,
            _vad_retry=True, _vad_parameters=relaxed_parameters,
            _model=model, _confidence_sink=relaxed_confidence,
        )
        relaxed_seconds = sum(
            max(0, timestamp_to_ms(item.end) - timestamp_to_ms(item.start))
            for item in relaxed
        ) / 1000.0
        if relaxed_seconds > speech_seconds:
            subtitles = relaxed
            if collect_confidence:
                confidence_rows = relaxed_confidence
            coverage = relaxed_seconds / audio_duration
            log.info("宽松 VAD 复检覆盖率提升至 %.4f，采用复检结果", coverage)
        else:
            log.info("宽松 VAD 未改善覆盖率，保留首次识别结果")

    elapsed = time.time() - t0
    speed = audio_duration / elapsed if elapsed > 0 else 0

    log.info(f"  识别耗时: {elapsed:.1f}s")
    log.info(f"  音频时长: {audio_duration:.1f}s ({audio_duration/3600:.1f}h)")
    log.info(f"  识别速度: {speed:.1f}x 实时")
    log.info(f"  字幕条数: {len(subtitles)}")

    if use_vad and _pinned_vad_options(language) is not None:
        if collect_confidence:
            subtitles, confidence_rows = _join_zero_duration(
                subtitles, language, confidence_rows, strict_vad=True,
            )
        else:
            subtitles = _join_zero_duration(subtitles, language, strict_vad=True)
    elif any(timestamp_to_ms(item.end) <= timestamp_to_ms(item.start) for item in subtitles):
        if collect_confidence:
            subtitles, confidence_rows = _join_zero_duration(
                subtitles, language, confidence_rows, strict_vad=False,
            )
        else:
            subtitles = _join_zero_duration(subtitles, language, strict_vad=False)

    if _confidence_sink is not None:
        _confidence_sink[:] = confidence_rows

    # 写入 SRT
    if output_path:
        log.info("[3/3] 写入 SRT")
        save_srt(output_path, subtitles)
        log.info(f"  完成!")
    if confidence_output:
        _save_confidence_json(confidence_output, language, confidence_rows)

    return subtitles


def transcribe_segment(audio_path: str,
                       start_sec: float,
                       end_sec: float,
                       model_size: str = "medium",
                       language: str = "en",
                       padding_sec: float = 1.5,
                       beam_size: int = 5,
                       compute_type: str = "float16") -> list:
    """Re-transcribe one disputed source-audio window and map timestamps back.

    The caller uses this only as evidence for a risk item. It intentionally does
    not write or replace the main SRT/translation.
    """
    if (not all(math.isfinite(x) for x in (start_sec, end_sec, padding_sec))
            or start_sec < 0 or end_sec <= start_sec or padding_sec < 0):
        raise ValueError("局部识别的起止时间或留白无效")
    clip_start = max(0.0, start_sec - padding_sec)
    clip_end = end_sec + padding_sec
    _preflight_cuda_runtime()
    from faster_whisper import WhisperModel

    model = _load_whisper_model(WhisperModel, model_size, compute_type)
    return _transcribe_window_with_model(
        model, audio_path, clip_start, clip_end, language, beam_size,
    )


def _transcribe_window_with_model(model, audio_path: str, start_sec: float,
                                  end_sec: float, language: str,
                                  beam_size: int) -> list:
    """Transcribe one absolute source window using an already loaded model."""
    if end_sec <= start_sec:
        raise ValueError("Window end must be later than start")
    segments, _ = model.transcribe(
        audio_path,
        language=language,
        beam_size=beam_size,
        vad_filter=False,
        word_timestamps=True,
        condition_on_previous_text=False,
        clip_timestamps=f"{start_sec},{end_sec}",
        initial_prompt=initial_prompt_for_language(language),
    )
    subtitles = []
    for segment in segments:
        text = segment.text.strip()
        if not text:
            continue
        # Current faster-whisper versions report absolute clip timestamps.
        # Older builds may return offsets, so only shift when clearly relative.
        segment_start = float(segment.start)
        segment_end = float(segment.end)
        if start_sec > 1 and segment_start < start_sec - 0.5:
            segment_start += start_sec
            segment_end += start_sec
        subtitles.append(Subtitle(
            id=len(subtitles) + 1,
            start=format_timestamp(segment_start),
            end=format_timestamp(segment_end),
            text=text,
        ))
    return subtitles


def transcribe_windows(audio_path: str, windows: list[dict],
                       model_size: str = "medium", language: str = "en",
                       beam_size: int = 5,
                       compute_type: str = "float16") -> None:
    """Load Whisper once and write every requested evidence window."""
    _preflight_cuda_runtime()
    from faster_whisper import WhisperModel

    log.info("Loading Whisper model once for %d risk windows", len(windows))
    model = _load_whisper_model(WhisperModel, model_size, compute_type)
    for position, window in enumerate(windows, start=1):
        start_sec = float(window["start"])
        end_sec = float(window["end"])
        output = Path(str(window["output"]))
        output.parent.mkdir(parents=True, exist_ok=True)
        log.info(
            "Risk window %d/%d: %.2fs-%.2fs",
            position, len(windows), start_sec, end_sec,
        )
        subtitles = _transcribe_window_with_model(
            model, audio_path, start_sec, end_sec, language, beam_size,
        )
        # An interrupted worker must not publish a partially written SRT.
        fd, staging = tempfile.mkstemp(dir=output.parent, suffix=".srt")
        os.close(fd)
        try:
            save_srt(staging, subtitles)
            os.replace(staging, output)
        finally:
            Path(staging).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(
        description="Whisper 语音识别 — 生成 SRT 字幕（接入鸣潮翻译管道）"
    )
    parser.add_argument("input", help="输入视频/音频文件路径")
    parser.add_argument("-o", "--output", default=None,
                        help="输出 SRT 文件路径 (默认: <input>.srt)")
    parser.add_argument("--model", default=None,
                        choices=["tiny", "base", "small", "medium", "large-v3", "distil-large-v3", "turbo"],
                        help="模型大小 (默认: 英语 distil-large-v3，非英语 turbo)")
    parser.add_argument("--language", default="en",
                        help="语言代码 (默认: en)")
    vad_mode = parser.add_mutually_exclusive_group()
    vad_mode.add_argument("--compatible-vad", action="store_true",
                          help="显式使用随附 Windows 兼容 VAD 识别日语或韩语整轨")
    vad_mode.add_argument("--no-vad", action="store_true",
                        help="关闭 VAD 静音过滤")
    parser.add_argument("--vad-min-coverage", type=float, default=0.015,
                        help="VAD 结果最低语音覆盖率，低于此值时宽松复检")
    parser.add_argument("--beam-size", type=int, default=3,
                        help="搜索宽度 (默认: 3)")
    parser.add_argument("--compute-type", default="float16",
                        choices=["int8_float16", "float16", "float32"],
                        help="计算精度 (默认: float16)")
    parser.add_argument("--verify-windows", action="store_true",
                        help="对整轨极少数异常时间窗做局部声学复检，保留首遍证据并要求回听")
    parser.add_argument("--skip-extract", action="store_true",
                        help="跳过音频提取（输入已经是音频文件）")
    parser.add_argument("--start", type=float, default=None,
                        help="仅重识别此源视频秒数开始的局部窗口")
    parser.add_argument("--end", type=float, default=None,
                        help="仅重识别此源视频秒数结束的局部窗口")
    parser.add_argument("--padding", type=float, default=1.5,
                        help="局部识别前后保留秒数（默认 1.5）")

    parser.add_argument(
        "--confidence-json",
        default=None,
        help="可选：写出逐句声学置信度元数据 JSON（供审校门禁引用，不改变 SRT）",
    )
    parser.add_argument(
        "--windows-json",
        default=None,
        help="JSON list of {start,end,output} windows; loads the model only once",
    )

    args = parser.parse_args()

    if args.model is None:
        args.model = (
            "distil-large-v3"
            if str(args.language or "en").strip().lower() == "en"
            else "turbo"
        )
    elif (
        args.model.startswith("distil-")
        and str(args.language or "en").strip().lower() != "en"
    ):
        log.warning(
            "模型 %s 为英语专用模型，识别 %s 建议使用 --model turbo 或 large-v3",
            args.model, args.language,
        )

    if args.compatible_vad:
        if (not _portable_vad_installed() or args.language not in ("ja", "ko")
                or args.windows_json or args.start is not None or args.end is not None):
            parser.error("--compatible-vad 仅适用于随附 Windows 环境的日语或韩语整轨")
    elif _portable_vad_installed():
        # The previous portable runtime effectively used no VAD. Never turn
        # filtering on across all existing Web jobs just because the DLL loads.
        args.no_vad = True

    if args.verify_windows and (not args.no_vad or not args.confidence_json or args.windows_json
                                or args.start is not None or args.end is not None):
        parser.error("--verify-windows 需要无 VAD 整轨及 --confidence-json")

    if args.output is None and not args.windows_json:
        base = os.path.splitext(args.input)[0]
        args.output = f"{base}.srt"

    if args.windows_json and (args.start is not None or args.end is not None):
        parser.error("--windows-json cannot be combined with --start/--end")
    if (args.start is None) != (args.end is None):
        parser.error("--start 和 --end 必须同时提供")

    def valid_range(start, end):
        return math.isfinite(start) and math.isfinite(end) and 0 <= start < end

    if args.start is not None and (not valid_range(args.start, args.end)
                                   or not math.isfinite(args.padding) or args.padding < 0):
        parser.error("无效的局部时间范围")
    windows = None
    if args.windows_json:
        try:
            windows = json.loads(Path(args.windows_json).read_text(encoding="utf-8"))
            if not isinstance(windows, list) or any(
                not isinstance(w, dict) or not isinstance(w.get("output"), str)
                or not w["output"].strip()
                or not valid_range(float(w["start"]), float(w["end"])) for w in windows
            ):
                raise ValueError
        except (TypeError, ValueError, KeyError, OSError, OverflowError):
            parser.error("无效的局部识别窗口")

    # Only the whole-track, no-VAD CLI can safely pre-load here. Leave
    # window timing, VAD preflight and already decoded WAV inputs unchanged.
    if (args.no_vad and args.confidence_json and not args.skip_extract
            and not args.input.lower().endswith(".wav")
            and windows is None and args.start is None):
        return _overlapped_track(args)

    audio_path = args.input
    try:
        if not args.skip_extract and not args.input.lower().endswith('.wav'):
            audio_path = extract_audio(args.input)
        _recognize(args, audio_path, windows)
    finally:
        if audio_path != args.input:
            _remove_extracted(audio_path)


def _overlapped_track(args):
    """Overlap FFmpeg with model startup. Never drive the GPU on a worker."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pcm") as pool:
        pending = pool.submit(extract_audio, args.input)
        try:
            _preflight_cuda_runtime()
            from faster_whisper import WhisperModel
            model = _load_whisper_model(WhisperModel, args.model, args.compute_type)
            _recognize(args, pending.result(), None, model=model)
        finally:
            # If model setup fails first, we still own any WAV in flight.
            if not pending.cancel() and pending.exception() is None:
                path = pending.result()
                if path != args.input:
                    _remove_extracted(path)


def _recognize(args, audio_path, windows, *, model=None):
    if windows is not None:
        transcribe_windows(
            audio_path=audio_path,
            windows=windows,
            model_size=args.model,
            language=args.language,
            beam_size=args.beam_size,
            compute_type=args.compute_type,
        )
    elif args.start is not None:
        subtitles = transcribe_segment(
            audio_path=audio_path,
            start_sec=args.start,
            end_sec=args.end,
            model_size=args.model,
            language=args.language,
            padding_sec=args.padding,
            beam_size=args.beam_size,
            compute_type=args.compute_type,
        )
        save_srt(args.output, subtitles)
        log.info("局部英文证据已写入 (%d 条)", len(subtitles))
    else:
        transcribe(
            audio_path=audio_path,
            model_size=args.model,
            language=args.language,
            output_path=args.output,
            use_vad=not args.no_vad,
            beam_size=args.beam_size,
            compute_type=args.compute_type,
            vad_min_coverage=args.vad_min_coverage,
            confidence_output=args.confidence_json,
            **({"_model": model} if model is not None else {}),
            **({"verify_windows": True} if args.verify_windows else {}),
        )


if __name__ == "__main__":
    main()

"""Offline English re-listening child. One model, bounded PCM, no source mutation."""
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time


def extract_pcm(video, start, end):
    import numpy as np
    # Seek on input. Cap bytes independently of demuxer duration metadata.
    raw = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start/1000:.3f}", "-i", str(video),
        "-t", f"{(end-start)/1000:.3f}", "-vn", "-sn", "-dn", "-ac", "1", "-ar", "16000",
        "-f", "s16le", "pipe:1",
    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=35, check=True,
       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    return np.frombuffer(raw[:(end-start)*32], dtype="<i2").astype("float32") / 32768


def vad_available(wt):
    # On Windows only use the pinned, verified build. A failed check never
    # imports the unsafe runtime in the task manager or model process.
    if sys.platform != "win32":
        return False
    try:
        return (wt._portable_vad_installed() and wt._select_vad_runtime()
                and wt._vad_import_safe())
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def recognize(model, pcm, vad):
    duration = len(pcm)//16
    if duration == 0:
        return [], False
    segments, _ = model.transcribe(
        pcm, language="en", beam_size=5, vad_filter=vad,
        word_timestamps=True, condition_on_previous_text=False,
        **({"vad_parameters": {"min_silence_duration_ms": 500, "speech_pad_ms": 300}} if vad else {}),
    )
    words = []
    for segment in segments:
        for w in segment.words or ():
            if not math.isfinite(w.start) or not math.isfinite(w.end):
                continue
            a, b = max(0, round(1000*w.start)), min(duration, round(1000*w.end))
            if a < b and w.word.strip():
                words.append([a, b, w.word.strip()])
    return words, vad


def _load_model():
    from pipeline.tools import whisper_transcribe as wt
    wt._preflight_cuda_runtime()
    vad = vad_available(wt)
    from faster_whisper import WhisperModel
    from huggingface_hub import hf_hub_download, errors

    started = time.perf_counter()
    for model_name in ("large-v3", "medium"):
        try:
            cache = Path(hf_hub_download("Systran/faster-whisper-" + model_name,
                                         "model.bin", local_files_only=True)).parent
        except (OSError, errors.LocalEntryNotFoundError):
            continue
        if (Path(cache)/"model.bin").is_file() and (Path(cache)/"tokenizer.json").is_file():
            break
    else:
        raise RuntimeError("offline Whisper weights unavailable")
    model = WhisperModel(str(cache), device="cuda", compute_type="float16", local_files_only=True)
    result = {"model":model_name, "vad_preflight":vad, "windows":[],
              "load_seconds":round(time.perf_counter()-started, 4)}
    return model, vad, result


def execute(video, windows, output, *, loaded=None):
    from pipeline.local_transcribe import MAX_LISTEN_MS, MAX_LISTEN_CUES
    if not (video.is_file() and 0 < len(windows) <= MAX_LISTEN_CUES
            and all(type(a) is int and type(b) is int and 0 <= a < b and b-a <= 60000
                    for a,b in windows)
            and sum(b-a for a,b in windows) <= MAX_LISTEN_MS
            and all(a[1] <= b[0] for a,b in zip(windows, windows[1:]))):
        raise ValueError("invalid listening budget")
    model, vad, result = loaded if loaded is not None else _load_model()
    for a,b in windows:
        start = time.perf_counter()
        pcm = extract_pcm(video, a, b)
        cut = time.perf_counter()
        try:
            words, used = recognize(model, pcm, vad)
        except (RuntimeError, ImportError, OSError, ValueError):
            if not vad:
                raise
            # Keep the same clipped audio; do not extract a longer region.
            vad = False
            words, used = recognize(model, pcm, False)
        result["windows"].append(dict(start=a, end=b, pcm_samples=len(pcm), words=words,
                                     vad=used, extract_seconds=round(cut-start,4),
                                     decode_seconds=round(time.perf_counter()-cut,4)))
    stage = output.with_suffix(".writing")
    stage.write_text(json.dumps(result,ensure_ascii=False),encoding="utf8")
    os.replace(stage,output)


def main():
    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root)]
    if sys.version_info[:2] == (3,12):
        sys.path.insert(1,str(root/".runtime_deps"))
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    request = Path(sys.argv[2])
    loaded = None
    if sys.argv[3:] == ["--warm"]:
        loaded = _load_model()
        # No video reads until the parent atomically submits its claimed plan.
        deadline = time.monotonic() + 120
        while not request.exists():
            if time.monotonic() >= deadline or not request.parent.is_dir():
                raise TimeoutError("no listening plan")
            time.sleep(0.05)
    windows = json.loads(request.read_text(encoding="utf8"))
    execute(Path(sys.argv[1]), windows, request.with_name("observations.json"), loaded=loaded)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("Local listening unavailable:", type(error).__name__, file=sys.stderr)
        sys.exit(1)

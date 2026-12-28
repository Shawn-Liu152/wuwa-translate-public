"""q78 regression tests: local-cache-first Whisper loading, KV prefix cache layout, Q2 prompt contracts, and Round 2 concurrency scaling."""
from pathlib import Path
import threading
import time
import pytest

from pipeline import long_video
from pipeline.parser.srt_parser import Subtitle
from pipeline.tools import whisper_transcribe as wt
from pipeline.translate.prompt_builder import load_prompt_builder


# ---- 1) Whisper local-cache-first loader + offline turbo fallback ----

def test_whisper_loader_prefers_local_cache_without_network():
    calls = []

    class FakeModel:
        def __init__(self, model_size, device="cuda", compute_type="float16", local_files_only=False):
            calls.append((model_size, compute_type, local_files_only))

    m = wt._load_whisper_model(FakeModel, "large-v3", "float16")
    assert isinstance(m, FakeModel)
    assert calls == [("large-v3", "float16", True)]


def test_whisper_loader_falls_back_to_remote_when_uncached():
    calls = []

    class FakeModel:
        def __init__(self, model_size, device="cuda", compute_type="float16", local_files_only=False):
            calls.append((model_size, local_files_only))
            if local_files_only:
                raise FileNotFoundError("not cached")

    m = wt._load_whisper_model(FakeModel, "medium", "float16")
    assert isinstance(m, FakeModel)
    assert calls == [("medium", True), ("medium", False)]


def test_whisper_loader_falls_back_from_offline_turbo_to_cached_large_v3():
    calls = []

    class FakeModel:
        def __init__(self, model_size, device="cuda", compute_type="float16", local_files_only=False):
            calls.append((model_size, local_files_only))
            if model_size == "turbo":
                raise RuntimeError("offline")

    m = wt._load_whisper_model(FakeModel, "turbo", "float16")
    assert isinstance(m, FakeModel)
    assert calls == [("turbo", True), ("turbo", False), ("large-v3", True)]


def test_whisper_loader_handles_minimal_test_stub_without_local_files_only():
    calls = []

    class MinimalStub:
        def __init__(self, model_size, device="cuda", compute_type="float16"):
            calls.append((model_size, device, compute_type))

    m = wt._load_whisper_model(MinimalStub, "tiny", "float16")
    assert isinstance(m, MinimalStub)
    assert calls == [("tiny", "cuda", "float16")]


# ---- 2) Q2 Prompt quality block + KV prefix cache order + synopsis stripper safety ----

@pytest.mark.parametrize("lang", ["en", "ja", "ko"])
def test_q78_prompt_has_register_adaptation_and_global_context_before_glossary(lang):
    data_dir = Path(__file__).resolve().parents[1] / "data"
    builder = load_prompt_builder(str(data_dir), source_language=lang)
    subs = [Subtitle(1, "00:00:01,000", "00:00:03,000", "Test line 1")]
    prompt = builder.build(
        subs,
        glossary={"Rover": "漂泊者"},
        all_subs=subs,
        global_context={
            "title": "Official Trailer",
            "source_synopsis": "Synopsis stays intact under source_local mode.",
            "entities": ["漂泊者"],
        },
    )
    assert "【译文自然度与语域自适应】" in prompt
    assert "【全局视频记忆】" in prompt
    assert "Synopsis stays intact under source_local mode." in prompt
    # Video-constant global context must precede per-batch glossary for KV prefix caching
    assert prompt.index("【全局视频记忆】") < prompt.index("【本批术语】")


# ---- 3) Round 2 concurrent scaling with default=2 compatibility ----

def test_round_two_scales_workers_when_parallelism_passed_and_keeps_default_two(monkeypatch):
    items = [
        {
            "key": f"k-{i}",
            "subtitle_id": i,
            "english": f"Sentence {i}.",
            "source_text": f"Sentence {i}.",
            "translated": f"句子{i}",
            "reasons": ["term_mismatch"],
            "review_required": True,
        }
        for i in range(1, 33)  # 4 batches of 8
    ]

    def measure_peak(parallelism_kw):
        active = 0
        peak = 0
        lock = threading.Lock()

        def fake_serial(batch, *a, **kw):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return {
                int(row["subtitle_id"]): {
                    "id": int(row["subtitle_id"]),
                    "decision": "keep",
                    "text": row["translated"],
                    "confidence": 0.95,
                    "reason": "ok",
                }
                for row in batch
            }

        class DummyTranslator:
            def preflight(self):
                pass
            def close(self):
                pass

        monkeypatch.setattr(long_video, "create_translator", lambda **kw: DummyTranslator())
        monkeypatch.setattr(long_video, "_round_two_serial", fake_serial)
        kwargs = {} if parallelism_kw is None else {"parallelism": parallelism_kw}
        decisions = long_video._round_two(items, "test-model", "key", "wuwa", **kwargs)
        assert len(decisions) == 32
        return peak

    assert measure_peak(None) == 2
    assert measure_peak(3) == 3
    assert measure_peak(6) == 4  # safely capped at 4

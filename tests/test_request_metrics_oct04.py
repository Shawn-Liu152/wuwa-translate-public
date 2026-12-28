"""Request observations persist safely through real batch state transitions."""
import json
import threading
from types import SimpleNamespace

import pytest

from pipeline import main, long_video
from pipeline.pipeline_manifest import PipelineCancelled, load_manifest, save_manifest, set_batch
from pipeline.translate.llm import LLMAuthenticationError, TranslateResult


def stats(*, outcome="success", elapsed=3.0, unknown=False, cancel=None):
    return {
        "transport_attempts": 2, "response_count": 1,
        "elapsed_seconds": elapsed, "first_token_seconds": .6,
        "first_visible_token_seconds": .8, "first_token_network_seconds": .2,
        "max_idle_seconds": .4, "coordinator_wait_seconds": .3,
        "retry_wait_seconds": .5, "tokens_in": None if unknown else 10,
        "tokens_out": None if unknown else 2, "reasoning_tokens": None if unknown else 1,
        "cached_tokens": None if unknown else 0,
        "reported_tokens_in": 10, "reported_tokens_out": 2,
        "usage_incomplete": unknown, "cancel_classification": cancel,
        "outcome": outcome, "last_http_status": 429 if unknown else 200,
        "usage_by_attempt": [
            {"tokens_in": None if unknown else 10, "tokens_out": None if unknown else 2,
             "reasoning_tokens": None if unknown else 1, "cached_tokens": None if unknown else 0,
             "content": "private-secret", "url": "https://secret.invalid/?signature=private-secret"},
        ],
        "content": "private-secret", "api_key": "private-secret", "prompt": "private-secret",
    }


def minimal_pipeline(monkeypatch):
    glossary = SimpleNamespace(extract_from_text=lambda *a, **kw: {}, list_all=lambda **kw: [])
    monkeypatch.setattr(main, "load_glossary_db", lambda *a, **kw: glossary)
    monkeypatch.setattr(main, "load_prompt_builder", lambda *a, **kw: object())
    import pipeline.translation_memory as memory
    monkeypatch.setattr(memory, "TranslationMemoryStore",
                        lambda *a: SimpleNamespace(list_all=lambda: []))
    for name in ("ENABLE_ALIAS", "ENABLE_JAPANESE_FILTER", "ENABLE_MUSIC_DETECTION",
                 "ENABLE_VALIDATION", "ENABLE_PROFILER"):
        monkeypatch.setattr(main.Config, name, False)


class R1Translator:
    def __init__(self, failure=None):
        self.failure = failure
        self.current = {}

    def translate(self, batch, **kwargs):
        self.current = stats(outcome="cancelled" if self.failure == "cancel" else
                             "authentication_error" if self.failure else "success",
                             unknown=bool(self.failure), cancel="user" if self.failure == "cancel" else None)
        if self.failure == "cancel":
            raise PipelineCancelled("private-secret")
        if self.failure:
            raise LLMAuthenticationError("private-secret", status_code=401)
        return [TranslateResult(item.id, item.text, "你好", tokens_in=999, tokens_out=99) for item in batch]

    def last_call_stats(self):
        return self.current


def run_r1(tmp_path, monkeypatch, translator, resume=False):
    minimal_pipeline(monkeypatch)
    source = tmp_path / "source.srt"
    source.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello.\n", encoding="utf8")
    manifest = tmp_path / "r1.json"
    monkeypatch.setattr(main, "create_translator", lambda **kw: translator)
    result = main.run_pipeline(str(source), str(tmp_path / "out.srt"), model="test", api_key="key",
                               batch_size=1, manifest_path=str(manifest), dedupe=False, resume=resume)
    return result, load_manifest(str(manifest))


@pytest.mark.parametrize("failure,error,state", [("auth", LLMAuthenticationError, "failed"),
                                                 ("cancel", PipelineCancelled, "pending")])
def test_r1_failure_and_cancel_stats_are_saved(tmp_path, monkeypatch, failure, error, state):
    with pytest.raises(error):
        run_r1(tmp_path, monkeypatch, R1Translator(failure))
    manifest = load_manifest(str(tmp_path / "r1.json"))
    batch = manifest["batches"]["0"]
    assert batch["state"] == state
    request = batch["metrics"]["request_observations"][0]
    assert request["transport_attempts"] == 2
    assert request["tokens_in"] is None and request["reported_tokens_in"] == 10
    assert manifest["metrics"]["request_stats"]["elapsed_seconds"] == 3
    assert "private-secret" not in json.dumps(batch["metrics"])


def test_r1_actual_usage_is_separate_from_legacy_and_resume_is_not_counted_again(tmp_path, monkeypatch):
    _, first = run_r1(tmp_path, monkeypatch, R1Translator())
    batch = first["batches"]["0"]["metrics"]
    assert batch["tokens_in"] == 999  # Existing compatibility fields unchanged.
    assert batch["request_stats"]["tokens_in"] == 10
    assert batch["request_stats"]["cached_tokens"] == 0
    assert batch["request_stats"]["elapsed_seconds"] == 3  # Waits are already inside elapsed.
    class Never(R1Translator):
        def translate(self, *a, **kw):
            pytest.fail("Complete resume must not send or create a new observation")
    _, second = run_r1(tmp_path, monkeypatch, Never(), resume=True)
    assert second["metrics"]["request_stats"] == first["metrics"]["request_stats"]
    assert len(second["batches"]["0"]["metrics"]["request_observations"]) == 1


def test_r1_failed_then_resumed_preserves_both_calls_without_inventing_usage(tmp_path, monkeypatch):
    with pytest.raises(LLMAuthenticationError):
        run_r1(tmp_path, monkeypatch, R1Translator("auth"))
    _, manifest = run_r1(tmp_path, monkeypatch, R1Translator(), resume=True)
    summary = manifest["metrics"]["request_stats"]
    assert summary["logical_calls"] == 2 and summary["elapsed_seconds"] == 6
    assert summary["tokens_in"] is None and summary["reported_tokens_in"] == 20
    assert summary["legacy_batches_without_stats"] == 0


def risks(count=1):
    return [{"subtitle_id": i, "key": f"risk-{i}", "english": f"Hello {i}.",
             "translated": "你好", "reasons": ["term_mismatch"]} for i in range(1, count + 1)]


class R2Translator:
    def __init__(self, failure=None, invalid_first=False):
        self.failure = failure
        self.invalid_first = invalid_first
        self.tls = threading.local()

    def _call_api(self, prompt):
        self.tls.calls = getattr(self.tls, "calls", 0) + 1
        self.tls.current = stats(outcome="cancelled" if self.failure == "cancel" else
                                "authentication_error" if self.failure else "success",
                                unknown=bool(self.failure), cancel="user" if self.failure == "cancel" else None)
        if self.failure == "cancel":
            raise PipelineCancelled("private-secret")
        if self.failure:
            raise LLMAuthenticationError("private-secret", status_code=401)
        if self.invalid_first and self.tls.calls == 1:
            return "malformed private-secret", 999, 99
        rows = json.loads(prompt)["items"]
        return json.dumps({"results": [{"id": row["id"], "decision": "keep",
            "text": row["round1_chinese"], "confidence": .95, "reason": "准确"} for row in rows]}), 999, 99

    def last_call_stats(self):
        return self.tls.current


def run_r2(tmp_path, monkeypatch, translator, count=1, resume=False):
    source = tmp_path / "risk.json"
    source.write_text("{}", encoding="utf8")
    target = tmp_path / "r2.json"
    monkeypatch.setattr(long_video, "_load_glossary", lambda *a, **kw: {})
    monkeypatch.setattr(long_video, "create_translator", lambda **kw: translator)
    result = long_video._round_two(risks(count), "test", "key", "wuwa",
                                  input_path=str(source), manifest_path=str(target), resume=resume)
    return result, load_manifest(str(target))


@pytest.mark.parametrize("failure,error,state", [("auth", LLMAuthenticationError, "failed"),
                                                 ("cancel", PipelineCancelled, "pending")])
def test_r2_failure_and_cancel_stats_are_saved(tmp_path, monkeypatch, failure, error, state):
    with pytest.raises(error):
        run_r2(tmp_path, monkeypatch, R2Translator(failure))
    manifest = load_manifest(str(tmp_path / "r2.json"))
    batch = manifest["batches"]["0"]
    assert batch["state"] == state
    assert batch["metrics"]["request_stats"]["elapsed_seconds"] == 3
    assert manifest["metrics"]["request_stats"]["response_count"] == 1
    assert "private-secret" not in json.dumps(batch["metrics"])


def test_r2_structured_retry_counts_each_logical_call_once(tmp_path, monkeypatch):
    _, manifest = run_r2(tmp_path, monkeypatch, R2Translator(invalid_first=True))
    batch = manifest["batches"]["0"]["metrics"]
    assert len(batch["request_observations"]) == 2
    assert batch["request_stats"]["tokens_in"] == 20
    assert batch["request_stats"]["elapsed_seconds"] == 6
    assert batch["request_stats"]["coordinator_wait_seconds"] == pytest.approx(.6)
    assert batch["request_stats"]["legacy_batches_without_stats"] == 0


def test_r2_parallel_combined_and_pending_resume_do_not_double_count(tmp_path, monkeypatch):
    _, first = run_r2(tmp_path, monkeypatch, R2Translator(), count=17)
    assert first["metrics"]["request_stats"]["logical_calls"] == 3
    assert first["metrics"]["request_stats"]["tokens_in"] == 30
    record = first["batches"]["0"]
    set_batch(first, "0", "failed", results=record["results"][:-1])
    save_manifest(str(tmp_path / "r2.json"), first)
    _, second = run_r2(tmp_path, monkeypatch, R2Translator(), count=17, resume=True)
    summary = second["metrics"]["request_stats"]
    assert summary["logical_calls"] == 4 and summary["tokens_in"] == 40
    assert summary["elapsed_seconds"] == 12
    assert len(second["batches"]["0"]["metrics"]["request_observations"]) == 2


def test_pipeline_metrics_combine_safe_observations_once_and_flag_legacy(tmp_path):
    paths = {key: str(tmp_path / name) for key, name in (
        ("round1_manifest", "r1.json"), ("round2_manifest", "r2.json"),
        ("metrics", "metrics.json"), ("final", "missing.srt"))}
    for stage in ("round1_manifest", "round2_manifest"):
        save_manifest(paths[stage], {"schema_version": 1, "options": {}, "batches": {
            "0": {"state": "success", "metrics": {"tokens_in": 999, **main._request_metrics([stats()])}},
        }})
    result = long_video._write_pipeline_metrics(paths, [], [], 0, 0)
    assert result["request_stats"]["tokens_in"] == 20
    assert result["request_stats"]["elapsed_seconds"] == 6
    assert "private-secret" not in json.dumps(result)
    legacy = load_manifest(paths["round1_manifest"])
    legacy["batches"]["0"]["metrics"] = {"tokens_in": 999, "tokens_out": 99}
    save_manifest(paths["round1_manifest"], legacy)
    result = long_video._write_pipeline_metrics(paths, [], [], 0, 0)
    assert result["request_stats"]["tokens_in"] is None
    assert result["request_stats"]["reported_tokens_in"] == 10
    assert result["request_stats"]["legacy_batches_without_stats"] == 1


def test_stale_previous_thread_observation_and_untrusted_values_are_not_reused():
    previous = stats()
    translator = SimpleNamespace(_call_stats_tls=SimpleNamespace(observation=previous),
                                 last_call_stats=lambda: previous)
    captured = main._capture_request_observation(translator, main._request_observation_marker(translator))
    assert captured["tokens_in"] is None and captured["elapsed_seconds"] is None
    hostile = stats()
    hostile.update(outcome=["private-secret"], last_http_status="private-secret", elapsed_seconds=float("nan"),
                   tokens_out=True, cancel_classification="private-secret")
    safe = main._safe_request_observation(hostile)
    assert safe["outcome"] == "unknown" and safe["tokens_out"] is None
    assert safe["elapsed_seconds"] is None and safe["cancel_classification"] is None
    assert "private-secret" not in json.dumps(safe)

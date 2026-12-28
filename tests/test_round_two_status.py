"""Round 2 combined checkpoints must describe the actual completed work."""
import json
import threading
import pytest

from pipeline import long_video
from pipeline.pipeline_manifest import load_manifest
from pipeline.pipeline_manifest import PipelineCancelled
from pipeline.translate.llm import LLMAuthenticationError


def _items(count=25):
    return [{
        "subtitle_id": index, "key": f"risk-{index}",
        "english": f"Fix {index}", "translated": f"旧译文 {index}",
        "reasons": ["term_mismatch"],
    } for index in range(1, count + 1)]


class _Translator:
    def _call_api(self, prompt):
        payload = json.loads(prompt)
        return json.dumps({"results": [{
            "id": item["id"], "decision": "keep",
            "text": item["round1_chinese"], "confidence": .95,
            "reason": "原译准确",
        } for item in payload["items"]]}, ensure_ascii=False), 1, 1


def _run(tmp_path, monkeypatch, translator=None, **kwargs):
    source = tmp_path / "risk.json"
    source.write_text('{"items":[]}', encoding="utf-8")
    target = tmp_path / "round2.json"
    monkeypatch.setattr(long_video, "_load_glossary", lambda *a, **kw: {})
    monkeypatch.setattr(long_video, "create_translator", lambda **kw: translator or _Translator())
    result = long_video._round_two(
        _items(), "test", "key", "wuwa", input_path=str(source),
        manifest_path=str(target), **kwargs,
    )
    return result, load_manifest(str(target))


def test_parallel_round_two_completed_checkpoint(tmp_path, monkeypatch):
    decisions, manifest = _run(tmp_path, monkeypatch)
    assert len(decisions) == 25
    assert all(batch["state"] == "success" for batch in manifest["batches"].values())
    assert manifest["status"] == "completed"
    assert manifest["metrics"]["successful_batches"] == len(manifest["batches"])


def test_parallel_partial_checkpoint_keeps_failed_batch_diagnostic(tmp_path, monkeypatch):
    class Incomplete(_Translator):
        def _call_api(self, prompt):
            response, tin, tout = super()._call_api(prompt)
            payload = json.loads(response)
            payload["results"] = [item for item in payload["results"] if item["id"] != 8]
            return json.dumps(payload, ensure_ascii=False), tin, tout
    decisions, manifest = _run(tmp_path, monkeypatch, Incomplete())
    assert len(decisions) == 24
    assert manifest["status"] == "partial"
    batch = manifest["batches"]["0"]
    assert batch["state"] == "failed"
    assert batch["diagnostic"]["missing_ids"] == [8]
    assert batch["diagnostic"]["stage"] == "round2"
    assert batch["metrics"]["response_attempts"] == 2
    assert len(batch["results"]) == 7
    calls = []
    class Recovery(_Translator):
        def _call_api(self, prompt):
            calls.append([item["id"] for item in json.loads(prompt)["items"]])
            return super()._call_api(prompt)
    recovered, resumed = _run(tmp_path, monkeypatch, Recovery(), resume=True)
    assert len(recovered) == 25
    assert resumed["status"] == "completed"
    assert calls == [[8]], "已接受的兄弟批次和部分结果不得重复付费"
    assert "diagnostic" not in resumed["batches"]["0"]


def test_parallel_fatal_checkpoint_preserves_completed_sibling(tmp_path, monkeypatch):
    success_done = threading.Event()
    class Fatal(_Translator):
        def _call_api(self, prompt):
            payload = json.loads(prompt)
            if payload["items"][0]["id"] == 9:
                assert success_done.wait(2)
                raise LLMAuthenticationError("private upstream text", status_code=401)
            result = super()._call_api(prompt)
            success_done.set()
            return result
    with pytest.raises(LLMAuthenticationError):
        _run(tmp_path, monkeypatch, Fatal())
    manifest = load_manifest(str(tmp_path / "round2.json"))
    assert manifest["status"] == "failed"
    assert manifest["batches"]["0"]["state"] == "success"
    assert len(manifest["batches"]["0"]["results"]) == 8
    assert manifest["batches"]["1"]["error_code"] == "authentication_error"


def test_parallel_cancelled_checkpoint_is_saved(tmp_path, monkeypatch):
    cancelled = threading.Event()
    class Cancelled(_Translator):
        def _call_api(self, prompt):
            result = super()._call_api(prompt)
            cancelled.set()
            return result
    with pytest.raises(PipelineCancelled):
        _run(tmp_path, monkeypatch, Cancelled(), cancel_check=cancelled.is_set)
    manifest = load_manifest(str(tmp_path / "round2.json"))
    assert manifest["status"] == "cancelled"
    assert not any(batch["state"] == "running" for batch in manifest["batches"].values())


def test_serial_cancelled_before_request_updates_checkpoint(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_text('{}', encoding="utf-8")
    target = tmp_path / "serial.json"
    monkeypatch.setattr(long_video, "_load_glossary", lambda *a, **kw: {})
    monkeypatch.setattr(long_video, "create_translator", lambda **kw: _Translator())
    with pytest.raises(PipelineCancelled):
        long_video._round_two(
            _items(1), "test", "key", "wuwa", input_path=str(source),
            manifest_path=str(target), cancel_check=lambda: True,
        )
    assert load_manifest(str(target))["status"] == "cancelled"

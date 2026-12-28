"""Safe, actionable incomplete translation errors without subtitle payloads."""
import json
import pytest

from pipeline import main
from tests.test_batch_retry import _StubTranslator, _run, _load
from pipeline.translation_diagnostics import sanitize_translation_diagnostic, translation_diagnostics_from_manifest
from pipeline.pipeline_manifest import create_manifest, save_manifest, load_manifest, set_batch
from pipeline.translate.llm import LLMAPIError


def test_persistent_missing_ids_have_actionable_diagnostic(tmp_path, monkeypatch):
    translator = _StubTranslator([{1: "你好"}])
    assert _run(tmp_path, monkeypatch, translator) == 2
    manifest = _load(tmp_path)
    batch = manifest["batches"]["0"]
    assert batch["error_code"] == "translation_incomplete"
    assert batch["diagnostic"] == {
        "stage": "round1", "batch_id": "0", "missing_ids": [2],
        "retry_action": "check_source_then_resume",
        "error_code": "translation_incomplete", "upstream_status": None,
    }
    assert len(translator.calls) == 3
    assert not (tmp_path / "output.srt").exists()


def test_progress_reports_successes_separately_from_processed(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "build_adaptive_batches", lambda subtitles, *a, **kw: [[item] for item in subtitles])
    details, legacy, diagnostics = [], [], []
    translator = _StubTranslator([{1: "你好"}])
    assert _run(
        tmp_path, monkeypatch, translator,
        progress_callback=lambda done, total: legacy.append((done, total)),
        progress_detail_callback=details.append,
        diagnostic_callback=diagnostics.append,
    ) == 2
    assert details[-1] == {"processed": 2, "successful": 1, "failed": 1, "pending": 0, "total": 2}
    assert legacy[-1] == (1, 2)
    assert diagnostics[0]["batch_id"] == "1"
    assert diagnostics[0]["missing_ids"] == [2]
    recovered = _StubTranslator([{2: "再见"}])
    assert _run(tmp_path, monkeypatch, recovered, resume=True) == 0
    assert recovered.calls == [[2]], "已成功批次不得因诊断改动重复付费"


@pytest.mark.parametrize("stage,action", [(["round1"], "resume_missing_batches"), ("round1", {"private": "text"})])
def test_diagnostic_sanitizer_handles_malformed_containers(stage, action):
    diagnostic = sanitize_translation_diagnostic({
        "stage": stage, "batch_id": "0", "missing_ids": [2],
        "retry_action": action,
    })
    assert diagnostic is None or diagnostic["retry_action"] == "check_source_then_resume"


def test_manifest_diagnostic_round_trip_is_allowlisted(tmp_path):
    source = tmp_path / "source.srt"
    source.write_text("source fixture", encoding="utf-8")
    manifest = create_manifest(str(source), {}, [])
    set_batch(manifest, "0", "failed", error="private text", error_code="translation_incomplete", diagnostic={
        "stage": "round1", "batch_id": "0", "missing_ids": [2, True, "private subtitle", 2, -1],
        "retry_action": "REDACTED_UPLOAD_CREDENTIAL", "error_code": "arbitrary code",
        "upstream_status": True, "response": "private subtitle",
    })
    target = tmp_path / "manifest.json"
    save_manifest(str(target), manifest)
    restored = load_manifest(str(target))
    diagnostic = restored["batches"]["0"]["diagnostic"]
    assert diagnostic == {
        "stage": "round1", "batch_id": "0", "missing_ids": [2],
        "retry_action": "check_source_then_resume", "error_code": "translation_incomplete",
        "upstream_status": None,
    }
    assert translation_diagnostics_from_manifest(restored) == [diagnostic]
    set_batch(restored, "0", "running")
    assert "diagnostic" not in restored["batches"]["0"]
    assert translation_diagnostics_from_manifest(restored) == []


def test_fatal_api_error_still_updates_processed_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "build_adaptive_batches", lambda subtitles, *a, **kw: [[item] for item in subtitles])
    details = []
    translator = _StubTranslator([{1: "你好"}, LLMAPIError("private response", status_code=503)])
    with pytest.raises(LLMAPIError):
        _run(tmp_path, monkeypatch, translator, progress_detail_callback=details.append)
    assert details[-1] == {"processed": 2, "successful": 1, "failed": 1, "pending": 0, "total": 2}

"""Regression tests for q67 optimizations:
- Entity guard hard tricky_terms grounded-target resolution + duplicate cue card merging
- SSE streaming cancel-check throttling (100ms window + instant close() abort)
- JobManager._is_current / _runtime_cancelled lightweight hot path without full _load()
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline.candidates import SourceCandidate
from pipeline.long_video import _merge_english_entity_guard_risks
from pipeline.parser.srt_parser import Subtitle
from pipeline.pipeline_manifest import PipelineCancelled
from pipeline.risk_queue import RiskItem
from pipeline.translate import llm as llm_module
from pipeline.translate.llm import OpenAICompatibleTranslator
from web import jobs as jobs_module


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def test_entity_guard_resolves_hard_tricky_terms_only_when_target_present_and_merges_existing_card():
    c_wua = SourceCandidate(
        "c-41", "00:01:00,000", "00:01:03,000",
        primary_evidence="Wua does it.", canonical_source_text="Wua does it.",
    )
    c_wave = SourceCandidate(
        "c-82", "00:02:00,000", "00:02:03,000",
        primary_evidence="Weathering Wave 3.0 launches soon.",
        canonical_source_text="Weathering Wave 3.0 launches soon.",
    )
    c_cartia = SourceCandidate(
        "c-76", "00:03:00,000", "00:03:03,000",
        primary_evidence="Cartia is great.", canonical_source_text="Cartia is great.",
    )
    c_luke = SourceCandidate(
        "c-79", "00:04:00,000", "00:04:03,000",
        primary_evidence="Luke got announced.", canonical_source_text="Luke got announced.",
    )
    subs = [
        Subtitle(41, c_wua.start, c_wua.end, "像鸣潮那样。"),
        Subtitle(82, c_wave.start, c_wave.end, "鸣潮3.0马上上线。"),
        Subtitle(76, c_cartia.start, c_cartia.end, "卡提亚很棒。"),
        Subtitle(79, c_luke.start, c_luke.end, "陆·赫斯正式公布了。"),
    ]
    existing_cartia = RiskItem(
        key="c-76",
        subtitle_id=76,
        start=c_cartia.start,
        end=c_cartia.end,
        score=5,
        reasons=["term_mismatch"],
        english=c_cartia.canonical_source_text,
        capcut_en=c_cartia.primary_evidence,
        whisper_en="",
        translated=subs[2].text,
        severity="medium",
        review_required=True,
    )

    merged = _merge_english_entity_guard_risks(
        [existing_cartia],
        [c_wua, c_wave, c_cartia, c_luke],
        subs,
        str(DATA_DIR),
        source_language="en",
        game="wuwa",
        entity_policy="contextual-ordinary-v1",
    )

    by_sub = {}
    for item in merged:
        by_sub.setdefault(item.subtitle_id, []).append(item)

    # Hard tricky terms already translated accurately ("鸣潮") produce zero false alarms.
    assert 41 not in by_sub
    assert 82 not in by_sub

    # Mistranslated hard tricky term ("Cartia" -> "卡提亚") merges into the existing single card.
    assert len(by_sub[76]) == 1
    card76 = by_sub[76][0]
    assert card76.key == "c-76"
    assert "term_mismatch" in card76.reasons
    assert any(r.startswith("unknown_entity:") and "Cartia" in r for r in card76.reasons)
    assert any(r.startswith("hallucinated_entity:") and "卡提亚" in r for r in card76.reasons)
    assert card76.severity == "high"
    assert card76.review_required is True
    # Original input RiskItem is not mutated in place.
    assert existing_cartia.reasons == ["term_mismatch"]

    # Non-hard advisory entry ("Luke", hard=false) stays flagged even when "陆·赫斯" appears.
    assert len(by_sub[79]) == 1
    assert any(r.startswith("unknown_entity:") and "Luke" in r for r in by_sub[79][0].reasons)


def test_consume_sse_throttles_cancel_checks_but_honors_interval_and_instant_close(monkeypatch):
    fake_now = [100.0]
    monkeypatch.setattr(llm_module.time, "monotonic", lambda: fake_now[0])

    # 1. Burst of 200 SSE lines within < 0.1s triggers cancel_check only at entry + exit (2 calls).
    checks = []
    translator = OpenAICompatibleTranslator(
        api_key="test-key",
        model="deepseek-v4.1-flash",
        base_url="https://example.invalid/v1",
        cancel_check=lambda: (checks.append(fake_now[0]) or False),
    )
    translator._begin_request_observation()
    translator._call_stats_tls.observation["_http_started"] = 100.0
    lines = [
        'data: {"choices":[{"delta":{"content":"a"}}]}' for _ in range(200)
    ] + ['data: {"choices":[{"delta":{},"finish_reason":"stop"}]}', "data: [DONE]"]
    resp = SimpleNamespace(iter_lines=lambda: iter(lines))
    text, _, _ = translator._consume_sse(resp)
    assert len(text) == 200
    assert len(checks) == 2, f"expected 2 cancel checks (entry+exit), got {len(checks)}"

    # 2. Once >= 0.1s elapses mid-stream, cancel_check fires promptly and cancels.
    cancelled = [False]
    t2 = OpenAICompatibleTranslator(
        api_key="test-key",
        model="deepseek-v4.1-flash",
        base_url="https://example.invalid/v1",
        cancel_check=lambda: cancelled[0],
    )
    t2._begin_request_observation()
    t2._call_stats_tls.observation["_http_started"] = 100.0

    def slow_lines():
        yield 'data: {"choices":[{"delta":{"content":"first"}}]}'
        fake_now[0] += 0.12
        cancelled[0] = True
        yield 'data: {"choices":[{"delta":{"content":"second"}}]}'
        yield "data: [DONE]"

    with pytest.raises(PipelineCancelled):
        t2._consume_sse(SimpleNamespace(iter_lines=slow_lines))

    # 3. close() (_closed_event) aborts on the very next SSE line even at 0.0s elapsed.
    t3 = OpenAICompatibleTranslator(
        api_key="test-key",
        model="deepseek-v4.1-flash",
        base_url="https://example.invalid/v1",
        cancel_check=lambda: False,
    )
    t3._begin_request_observation()
    t3._call_stats_tls.observation["_http_started"] = 100.0

    def close_mid_stream():
        yield 'data: {"choices":[{"delta":{"content":"hi"}}]}'
        t3._closed_event.set()
        yield 'data: {"choices":[{"delta":{"content":"never"}}]}'
        yield "data: [DONE]"

    with pytest.raises(PipelineCancelled):
        t3._consume_sse(SimpleNamespace(iter_lines=close_mid_stream))


def test_job_manager_is_current_and_runtime_cancelled_skip_full_load(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_module, "JOBS_ROOT", tmp_path)
    manager = jobs_module.JobManager()
    job_id = "jobq6701"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    record = job_dir / "job.json"
    record.write_text(
        json.dumps({"id": job_id, "generation": 2, "status": "running"}),
        encoding="utf-8",
    )

    def forbidden_load(_job_id):
        raise AssertionError("_is_current must not invoke heavy _load()")

    monkeypatch.setattr(manager, "_load", forbidden_load)
    assert manager._is_current(job_id, 2) is True
    assert manager._runtime_cancelled(job_id, 2) is False
    assert manager._is_current(job_id, 1) is False
    assert manager._runtime_cancelled(job_id, 1) is True

    record.write_text(
        json.dumps({"id": job_id, "generation": 2, "status": "cancelled"}),
        encoding="utf-8",
    )
    assert manager._is_current(job_id, 2) is False
    assert manager._runtime_cancelled(job_id, 2) is True

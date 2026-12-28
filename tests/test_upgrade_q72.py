"""q72 regressions for source coverage and semantic review."""

import pytest

from pipeline.candidates import SourceCandidate, build_english_union, build_source_union, union_to_subtitles
from pipeline.config import Config
from pipeline.long_video import _evaluate_evidence_review_decision, _evaluate_round_two_decision
from pipeline.parser.srt_parser import Subtitle, subtitle_key
from pipeline.risk_queue import _semantic_marker_issues, build_risk_queue, triage_risk_item
from pipeline.risk_queue_store import merge_risk_views
from pipeline.translate.review_policy import deterministic_decision


@pytest.mark.parametrize("language,text", [
    ("en", "Only the second track"),
    ("ja", "副音声だけです"),
    ("ko", "보조 자막만 있어요"),
])
def test_secondary_track_without_primary_preserves_evidence(language, text):
    cue = Subtitle(7, "00:00:03,000", "00:00:05,000", text)
    result, = build_source_union([], [cue], source_language=language)
    assert result.key == subtitle_key(cue)
    assert result.source_language == language
    assert (result.start, result.end) == (cue.start, cue.end)
    assert (result.secondary_start, result.secondary_end) == (cue.start, cue.end)
    assert (result.primary_evidence, result.secondary_evidence) == ("", text)
    assert (result.primary_coverage, result.secondary_coverage) == (0.0, 1.0)
    assert result.flags == ["capcut_missing" if language == "en" else "primary_missing"]
    assert union_to_subtitles([result]) == [Subtitle(1, cue.start, cue.end, text)]


@pytest.mark.parametrize("language", ["en", "ja", "ko"])
def test_empty_tracks_and_matched_tracks(language):
    assert build_source_union([], [], source_language=language) == []
    cue = Subtitle(1, "00:00:00,000", "00:00:04,000", "Rover")
    result, = build_source_union([cue], [cue], source_language=language)
    assert (result.primary_evidence, result.secondary_evidence) == ("Rover", "Rover")
    assert (result.primary_coverage, result.secondary_coverage) == (1.0, 1.0)
    assert result.flags == []


@pytest.mark.parametrize("language", ["en", "ja", "ko"])
def test_secondary_coverage_uses_each_secondary_interval(language):
    primary = Subtitle(1, "00:00:00,000", "00:00:04,000", "Rover")
    partial = Subtitle(2, "00:00:03,000", "00:00:06,000", "Partial")
    isolated = Subtitle(3, "00:00:07,000", "00:00:08,000", "Separate")
    first, second, third = build_source_union(
        [primary], [isolated, partial], source_language=language,
    )
    assert first.secondary_coverage == 0.25
    assert second.primary_coverage == pytest.approx(1 / 3)
    assert third.primary_coverage == 0.0
    assert second.primary_evidence == third.primary_evidence == ""


def test_legacy_english_wrapper_reports_zero_coverage_for_an_unmatched_tail():
    matched = Subtitle(1, "00:00:00,000", "00:00:02,000", "Matched")
    tail = Subtitle(2, "00:00:02,000", "00:00:05,000", "Extra")
    first, last = build_english_union([matched], [matched, tail])
    assert first.capcut_coverage == first.whisper_coverage == 1.0
    assert last.capcut_coverage == 0.0
    assert last.whisper_coverage == 1.0
    assert last.flags == ["capcut_missing"]


def _korean_queue(source, target):
    cue = Subtitle(1, "00:00:00,000", "00:00:02,000", target)
    candidate = SourceCandidate(
        "ko-test", cue.start, cue.end, source_language="ko",
        primary_evidence=source, secondary_evidence=source,
    )
    return build_risk_queue([candidate], [cue])


@pytest.mark.parametrize("source,target", [
    ("만약 실패하면 다시 해", "但失败了，再来。"),
    ("만약 실패하면 다시 해", "失败了，再来。"),
    ("만약에 실패하면 다시 해", "因为失败了，所以重来。"),
    ("하지만 만약 실패하면 다시 해", "但是失败了，再来。"),
    ("만약 실패하면，다시 해", "虽说失败了，却又重来。"),
    ("만약 실패하면 다시 해", "主要是失败了，再来。"),
    ("실패한다면 다시 해", "不过失败了，再来。"),
])
def test_korean_dropped_condition_requires_human_even_on_keep(monkeypatch, source, target):
    monkeypatch.setattr(Config, "RISK_TRUST_KEEP_SCOPE", "all")
    assert "condition_marker_missing" in _semantic_marker_issues(source, target, "ko")
    risk, = _korean_queue(source, target)
    assert "condition_marker_missing" in risk.reasons
    assert risk.review_required
    assert not triage_risk_item(risk, whitelist={})[0]
    keep = dict(key=risk.key, decision="keep", confidence=1.0, state="review")
    view, = merge_risk_views([risk.to_dict()], [keep], whitelist={})
    assert view["state"] == "review"
    assert not view["auto_resolved"]


@pytest.mark.parametrize("source,target", [
    ("만약 실패하면 다시 해", "如果失败就重来。"),
    ("만약에 실패하면 다시 해", "失败的话就重来。"),
    ("하지만 만약 실패하면 다시 해", "但要是失败了，就再来。"),
    ("실패한다면 다시 해", "假如失败，就再来。"),
    ("만약 실패하면 다시 해", "不过，若失败就重来。"),
    ("하지만 다시 해", "但是再来一次。"),
    ("늦었지만 다시 해", "虽然晚了，但再来一次。"),
    ("실패했는데 다시 해", "失败了，却又再来。"),
    ("실패했으니까 다시 해", "因为失败了，所以重来。"),
    ("예언에 따르면", "但是根据预言"),
    ("만약의 경우지만", "但这只是以防万一"),
])
def test_korean_condition_and_contrast_controls(source, target):
    assert "condition_marker_missing" not in _semantic_marker_issues(source, target, "ko")


@pytest.mark.parametrize("source,target", [
    ("예언에 따르면", "根据预言"),
    ("도착하는데", "到达时"),
    ("정리하면", "总结一下"),
])
def test_korean_background_markers_keep_existing_advisory(source, target):
    risk, = _korean_queue(source, target)
    assert risk.reasons == ["condition_marker_missing"]
    assert not risk.review_required


def test_korean_condition_does_not_mask_negation():
    source = "만약 갈 수 없으면 다시 해"
    assert _semantic_marker_issues(source, "但去了，再来。", "ko") == {
        "negation_missing", "condition_marker_missing",
    }
    assert _semantic_marker_issues(source, "如果去了，再来。", "ko") == {"negation_missing"}


def test_korean_keep_cannot_verify_missing_condition_at_review_gate():
    risk, = _korean_queue("만약 실패하면 다시 해", "但失败了，再来。")
    keep = dict(decision="keep", confidence=1.0, text=risk.translated)
    for evaluate in (_evaluate_round_two_decision, _evaluate_evidence_review_decision):
        outcome = evaluate(risk.to_dict(), keep, {})
        assert not outcome["accepted"]
        assert "condition_marker_missing" in outcome["validation_reasons"]


@pytest.mark.parametrize("target,accepted", [
    ("但失败了，再来 2 次。", False),
    ("如果失败了，再来 2 次。", True),
])
def test_korean_number_patch_cannot_resolve_a_dropped_condition(target, accepted):
    risk, = _korean_queue("만약 실패하면 3 번 다시 해", target)
    item = risk.to_dict()
    assert "number_mismatch" in risk.reasons
    patch = deterministic_decision(item)
    assert patch["decision"] == "replace"
    outcome = _evaluate_evidence_review_decision(item, patch, {})
    assert outcome["accepted"] is accepted
    if accepted:
        assert outcome["text"] == target.replace("2", "3")
    else:
        assert "condition_marker_missing" in outcome["validation_reasons"]
        assert outcome["text"] == target
        assert outcome["applied"] == "round1"

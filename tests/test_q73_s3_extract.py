"""Only the two structural exceptions approved for q73."""

import json

import pytest

from pipeline import long_video
from pipeline.candidates import SourceCandidate
from pipeline.parser.srt_parser import Subtitle
from pipeline.preprocess.source_arbitration import ArbitrationKnowledge
from pipeline.risk_queue import _semantic_marker_issues, build_risk_queue


def _pair(source, target):
    line = Subtitle(1, "00:00:00,000", "00:00:03,000", target)
    return SourceCandidate("c", line.start, line.end, primary_evidence=source), line


@pytest.mark.parametrize("source,target,flag,missing", [
    ("Not until dawn did we depart.", "直到天亮我们才出发。", "negation_missing", False),
    ("NOT UNTIL the test ended DID she rest.", "直到考试结束，她才休息。", "negation_missing", False),
    ("Not until dawn did we depart.", "天亮了，我们出发了。", "negation_missing", True),
    ("Not until dawn did we depart.", "直到天亮。我们才出发。", "negation_missing", True),
    ("Not until dawn did we depart.", "直到天亮。", "negation_missing", True),
    ("Not until dawn did he say he couldn't walk.", "直到天亮他才说能走。", "negation_missing", True),
    ("Not until dawn. Did we depart?", "直到天亮我们才出发。", "negation_missing", True),
    ("If and only if both pass, proceed.", "当且仅当两项都通过时继续。", "condition_marker_missing", False),
    ("If and only if both pass, proceed.", "两项都通过后继续。", "condition_marker_missing", True),
    ("If and only if both pass, check whether it fits.", "当且仅当两项都通过时检查。", "condition_marker_missing", True),
    ("Unless both pass, stop.", "当且仅当两项都通过时停下。", "condition_marker_missing", True),
])
def test_marker_evidence_is_local(source, target, flag, missing):
    assert (flag in _semantic_marker_issues(source, target)) is missing
    cue, line = _pair(source, target)
    cards = build_risk_queue([cue], [line], source_language="en")
    assert any(flag in card.reasons for card in cards) is missing


@pytest.fixture
def findings(tmp_path, monkeypatch):
    # Use only synthetic locks; do not load a user glossary or translation memory.
    monkeypatch.setattr(ArbitrationKnowledge, "from_data_dir", classmethod(
        lambda cls, *a, **kw: cls(source_language="en")
    ))

    def run(source, target, hard=True):
        lock = {"pattern": "Lumina", "correct": "阿玛拉", "hard": hard}
        (tmp_path / "tricky_terms.json").write_text(json.dumps([lock]), encoding="utf-8")
        cue, line = _pair(source, target)
        cards = long_video._merge_english_entity_guard_risks(
            [], [cue], [line], tmp_path, entity_policy="contextual-ordinary-v1",
        )
        return [reason for card in cards if card.review_required
                for reason in card.reasons if reason.startswith("hallucinated_entity:")]

    return run


@pytest.mark.parametrize("prefix", ["在", "于"])
@pytest.mark.parametrize("suffix", ["里", "中", "内"])
def test_unique_locked_location_only(findings, prefix, suffix):
    source = "We waited inside the Lumina."
    target = f"我们{prefix}阿玛拉{suffix}等候。"
    assert not findings(source, target)
    assert findings(source, target, hard=False)
    assert findings(source, target + "我叫诺维尔。") == ["hallucinated_entity:诺维尔"]


@pytest.mark.parametrize("source,target", [
    ("We stayed home.", "我们在阿玛拉里等候。"),
    ("We stayed in Lumina-East.", "我们在阿玛拉里等候。"),
    ("We stayed in Lumina.", "我叫阿玛拉。"),
    ("We stayed in Lumina.", "我们在阿玛拉中等候。她叫阿玛拉。"),
    ("We stayed in Lumina.", "我们在阿玛拉里等候。她叫阿玛拉里。"),
    ("We stayed in Lumina.", "我们在阿玛拉里诺维尔等候。"),
])
def test_unverified_location_cannot_suppress_a_name(findings, source, target):
    assert findings(source, target)

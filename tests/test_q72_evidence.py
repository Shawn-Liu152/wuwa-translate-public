"""Regression cases for bilingual risk evidence."""

import pytest

from pipeline import long_video as lv
from pipeline.candidates import SourceCandidate
from pipeline.parser.srt_parser import Subtitle
from pipeline.risk_queue import _semantic_marker_issues


@pytest.mark.parametrize("source,target,language,missing", [
    ("Won't you have a seat?", "请坐吧？", "en", False),
    ("Won’t you take a seat?", "请您坐下吧。", "en", False),
    ("Won't you have a seat?", "请走吧", "en", True),
    ("Won't you have a seat?", "他要坐下", "en", True),
    ("You won't have a seat.", "请坐吧", "en", True),
    ("Won't you have a seat? I can't.", "请坐吧？", "en", True),
    ("Won't you have a seat?", "请坐吧，我同意", "en", True),
    ("의식이 없는 방랑자", "失去意识的漂泊者", "ko", False),
    ("의식이 없는 방랑자", "清醒的漂泊者", "ko", True),
    ("의식이 없는 방랑자도 갈 수 없다", "失去意识的漂泊者也能去", "ko", True),
    ("의식이 없는 방랑자", "恢复意识的漂泊者", "ko", True),
    ("할 수 없는 일", "失去意识", "ko", True),
])
def test_negation_evidence(source, target, language, missing):
    assert ("negation_missing" in _semantic_marker_issues(source, target, language)) is missing


@pytest.mark.parametrize("source,target,expected", [
    ("I stayed in the Sonorosphere.", "我在索诺拉里待了很久", False),
    ("I stayed in the Sonorosphere.", "我在索诺拉里待了很久，诺拉里来了", True),
    ("I stayed in the Sonorosphere.", "我叫诺拉里", True),
    ("I stayed home.", "我在索诺拉里待了很久", True),
    ("I stayed in the Sonorosphere.", "我在索诺拉里发现了阿玛拉", True),
])
def test_entity_boundary_preserves_other_names(source, target, expected):
    line = Subtitle(1, "00:00:00,000", "00:00:01,500", target)
    c = SourceCandidate("c", line.start, line.end, primary_evidence=source, canonical_source_text=source)
    cards = lv._merge_english_entity_guard_risks(
        [], [c], [line], "data", entity_policy="contextual-ordinary-v1",
    )
    found = [r for item in cards for r in item.reasons if r.startswith("hallucinated_entity:")]
    assert bool(found) is expected
    if "阿玛拉" in target:
        assert found == ["hallucinated_entity:阿玛拉"]


@pytest.mark.parametrize("source,target,flag,missing", [
    ("If it breaks, leave.", "一旦破裂就走", "condition_marker_missing", False),
    ("Unless it breaks, leave.", "一旦破裂就走", "condition_marker_missing", True),
    ("If it breaks, leave.", "破裂后就走", "condition_marker_missing", True),
    ("Even if it rains.", "哪怕下雨", "condition_marker_missing", False),
    ("Even if it rains.", "就算下雨也一样", "condition_marker_missing", False),
    ("Even if it rains.", "一旦下雨", "condition_marker_missing", True),
    ("If it rains, even if it pours.", "哪怕下大雨", "condition_marker_missing", True),
    ("It wasn't until later that I saw her.", "直到后来我才见到她", "negation_missing", False),
    ("It wasn't until later that I saw her.", "后来我见到她", "negation_missing", True),
    ("It wasn't until later that he couldn't see.", "直到后来他才看清", "negation_missing", True),
])
def test_condition_and_delayed_action(source, target, flag, missing):
    assert (flag in _semantic_marker_issues(source, target)) is missing


@pytest.mark.parametrize("overlap,primary,fragment,expected", [
    (True, False, "waxing and waning like the moon", True),
    (True, True, "waxing and waning like the moon", False),
    (False, False, "waxing and waning like the moon", False),
    (True, False, "like the moon", False),
    (True, False, "waxing and waning unlike the moon", False),
])
def test_secondary_overlap_keeps_both_sources(overlap, primary, fragment, expected):
    from pipeline.risk_queue import build_risk_queue
    first = SourceCandidate("a", "00:00:00,000", "00:00:06,000",
                            primary_evidence="I think it's waxing and waning like the moon.")
    second = SourceCandidate("b", "00:00:04,000" if overlap else "00:00:07,000", "00:00:10,000",
                             primary_evidence="A new thought" if primary else "",
                             secondary_evidence=fragment + ", I see.")
    lines = [Subtitle(1, first.start, first.end, "就像月亮一样有盈亏"),
             Subtitle(2, second.start, second.end, "月有阴晴圆缺，我明白了")]
    cards = build_risk_queue([first, second], lines, source_language="en")
    hits = [r for r in cards if "repeated_clause" in r.reasons]
    assert bool(hits) is expected
    if expected:
        assert len(hits) == 1 and hits[0].review_required and hits[0].needs_audio_evidence
        assert hits[0].subtitle_id == 2 and not hits[0].primary_evidence
    assert second.secondary_evidence == fragment + ", I see."

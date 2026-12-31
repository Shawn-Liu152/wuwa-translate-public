import pytest

from pipeline.candidates import SourceCandidate
from pipeline.parser.srt_parser import Subtitle
from pipeline.risk_queue import build_risk_queue, _semantic_marker_issues


def reasons(source, translated):
    cue = SourceCandidate("key", "00:00:00,000", "00:00:05,000",
                          primary_evidence=source, source_language="en")
    rows = build_risk_queue([cue], [Subtitle(1, cue.start, cue.end, translated)])
    return {r for item in rows for r in item.reasons}


@pytest.mark.parametrize("brand", ["YouTube", "Discord"])
def test_platform_grounded_in_this_cue_only(brand):
    assert "english_residue" not in reasons(f"Look at {brand} today.", f"今天看看{brand}吧")
    for source in ("Nothing here.", f"I prefer My{brand}.", f"Check {brand}Plus."):
        assert "english_residue" in reasons(source, f"你看{brand}")
    for translated in (f"{brand} 是 Violet", f"加入{brand}Plus", f"加入 {brand} {brand}"):
        assert "english_residue" in reasons(f"Join {brand}", translated)


def test_entity_and_source_evidence_are_distinct():
    assert "english_residue" in reasons("That Tacet Discord is coming.", "那个 Discord 来了")
    assert "english_residue" in reasons("The discord spread everywhere.", "Discord 到处蔓延")
    assert "english_residue" in reasons("Our Discord server", "我们的discord群")
    assert "english_residue" in reasons("Look at Joe.", "你看Joe")
    assert "english_residue" in reasons("Look at youtube.", "你看 YOUTUBE8 Xander")


@pytest.mark.parametrize("source,translation", [
    ("If you look at the map, it has three roads.", "你看地图，有三条路"),
    ("If you take a look at the bridges, they have two arches.", "你看看那些桥，有两个拱"),
])
def test_present_observation_needs_an_explicit_discourse_equivalent(source, translation):
    assert not _semantic_marker_issues(source, translation)
    assert "condition_marker_missing" in _semantic_marker_issues(source, "这里有条路")


@pytest.mark.parametrize("source", [
    "If you look at the light, it will blind you.",
    "If you look at me, it is yours.",
    "If you look at the price, it has a discount.",
    "If you look at the map, it gives you a bonus.",
    "If you look at it, it is only visible if you win.",
    "If you take a look at it, it might be yours.",
    "If you see the map, it has three roads.",
    "If you look at the map, it is open unless the gate is locked.",
])
def test_real_conditions_stay_blocking(source):
    assert "condition_marker_missing" in _semantic_marker_issues(source, "你看地图，有三条路")


def test_denial_is_not_a_discardable_filler():
    assert "negation_missing" in _semantic_marker_issues("Yeah. No, she cannot do this.", "对，她能做")

@pytest.mark.parametrize("source,translation", [
    ("If you look at the map, it has three roads.", "你看地图，有两条路"),
    ("If you look at the map, it has one road.", "你看地图，有十五条路"),
    ("If you look at night, it has three lights.", "你看塔上，有三盏灯"),
    ("If you look at a distance, it has 2 dots.", "你看这里有2个点"),
    ("If you look at the tower, it has 3.5 floors.", "你看塔有3层"),
])
def test_numbers_and_viewing_conditions_cannot_be_discarded(source, translation):
    assert "condition_marker_missing" in _semantic_marker_issues(source, translation)


def test_numeric_count_can_be_written_in_chinese():
    assert not _semantic_marker_issues("If you look at the map, it has 2 roads.", "你看地图有两条路")

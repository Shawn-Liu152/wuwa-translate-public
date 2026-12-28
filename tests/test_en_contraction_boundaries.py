"""Ordinary contractions must survive glossary entity normalization."""
import pytest

from pipeline.preprocess.en_entity_normalize import normalize_en_entities

GLOSSARY = {"Ragunna": "拉古那", "Jingran": "景燃", "Qingxiao": "清宵"}


@pytest.mark.parametrize("source", [
    "we're gonna see",
    "We're gonna see if we're gonna get emotional today.",
    "you're gonna get emotional",
    "they're gonna see",
    "we’re gonna see",
    "you’re gonna get emotional",
    "they’re gonna see",
])
def test_contraction_tail_is_not_a_fuzzy_entity(source, tmp_path):
    result = normalize_en_entities(source, glossary=GLOSSARY, data_dir=str(tmp_path))
    assert result.text == source
    assert "Ragunna" not in result.canonical


@pytest.mark.parametrize("source,expected", [
    ("We're gonna travel to Ragunna.", "We're gonna travel to Ragunna."),
    ("Jingram's arrival in Ragunna", "Jingram's arrival in Ragunna"),
    ("jin Gran is here", "Jingran is here"),
    ("Qing Xiao is here", "Qingxiao is here"),
])
def test_real_entity_recovery_preserves_neighboring_grammar(source, expected, tmp_path):
    result = normalize_en_entities(source, glossary=GLOSSARY, data_dir=str(tmp_path))
    assert result.text == expected

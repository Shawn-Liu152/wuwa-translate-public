"""Game glossary recovery must not turn ordinary grammar into entities."""
import pytest

from pipeline.preprocess.en_entity_normalize import normalize_en_entities

GLOSSARY = {
    "Weapon": "武器", "Violet": "薇尔莉特", "Rover": "漂泊者",
    "Jiyan": "忌炎", "Youhu": "釉瑚", "Cleanse": "解控",
    "Sword": "迅刀", "Knockback": "击退", "Phoebe": "菲比",
    "Jingran": "景燃", "Qingxiao": "清宵", "Ragunna": "拉古那",
}


@pytest.mark.parametrize("source", [
    "We can pray for guidance.",
    "We don't have much time.",
    "We can’t keep up.",
    "Let us have our free action.",
    "Let's go. Let's go.",
    "Let's go over here now.",
    "Hi Yangyang!",
    "Hi Yang Yang!",
    "You get paid for the work you do.",
    "You go take your nap.",
    "How you can see the inspirations?",
    "When did that get so hard?",
    "Now back at our home.",
    "May your pet be clear.",
])
def test_ordinary_grammar_is_not_recovered_as_a_glossary_entity(source, tmp_path):
    result = normalize_en_entities(source, glossary=GLOSSARY, data_dir=str(tmp_path))
    assert result.text == source


@pytest.mark.parametrize("source, expected", [
    ("jin Gran is here", "Jingran is here"),
    ("Qing Xiao's sword", "Qingxiao's Sword"),
    ("Jingram's arrival in Ragunna", "Jingram's arrival in Ragunna"),
    ("We can follow Rover.", "We can follow Rover."),
    ("Youhu's Weapon", "Youhu's Weapon"),
])
def test_real_names_and_possessives_still_recover(source, expected, tmp_path):
    result = normalize_en_entities(source, glossary=GLOSSARY, data_dir=str(tmp_path))
    assert result.text == expected

"""回归测试：实体归一化不得把普通英文词污染成角色名。

真实素材实证（2026-08-10 EN lWgwc_xNzrg）：
- Whisper 原文 "It's so full over." 正确
- union/translate 输入变成 "It's so full Rover." ← _strip_attached_forms 的
  missing_initial 分支把 "over"(== "Rover"[1:]) 误判为 Rover 丢首字母
- 最终译文被带偏（角色名凭空出现）

修复：missing_initial 只对 surface >= 5 字符生效（canonical >= 6），
4 字符普通词（over/no/ever/very 等）不再触发。
"""
import pytest

from pipeline.preprocess.en_entity_normalize import normalize_en_entities


GLOSSARY = {
    "Jingran": "景燃",
    "Rover": "漂泊者",
    "Phrolova": "弗洛洛",
    "Qingxiao": "清宵",
}


def test_common_word_over_not_corrupted_to_rover():
    result = normalize_en_entities("It's so full over.", glossary=GLOSSARY)
    assert result.text == "It's so full over.", (
        f"普通词 over 被污染成角色名: {result.text!r}"
    )
    assert "Rover" not in result.text


def test_common_words_not_corrupted_by_missing_initial():
    """丢首字母恢复不得误伤 4 字符以内的普通英文词。"""
    for phrase in ("no way", "ever since", "very good", "over here"):
        result = normalize_en_entities(phrase, glossary=GLOSSARY)
        assert result.text == phrase, f"{phrase!r} -> {result.text!r}"


def test_real_missing_initial_still_recovered():
    """真正的丢首字母（ingran→Jingran，>=5 字符）仍恢复。"""
    result = normalize_en_entities("ingran is here", glossary=GLOSSARY)
    assert result.text == "Jingran is here"


def test_attached_form_stripping_still_works():
    """粘连形式（RoverX）剥离仍生效——大写上下文才触发。"""
    result = normalize_en_entities("RoverX is coming", glossary=GLOSSARY)
    assert result.text == "Rover is coming"


@pytest.mark.parametrize(
    "source",
    [
        "What's going on here?",
        "the story's going to continue",
        "I can't pronounce her name",
        "It's Rover.",
    ],
)
def test_grammar_fragments_are_not_canonicalized_as_character_names(source):
    """Contractions and possessives are grammar, not split ASR name evidence."""
    result = normalize_en_entities(source, glossary=GLOSSARY | {
        "Suoming": "锁暝",
        "Jiyan": "忌炎",
    })
    assert result.text == source
    assert result.canonical in {(), ("Rover",)}


@pytest.mark.parametrize(
    "source",
    [
        "If Jinhsi misses, do not use her skill.",
        "Unless Jinhsi misses, use her skill.",
        "When Jinhsi misses, wait for her next attack.",
        "Only Jinhsi can use this skill.",
        "No Jinhsi follow-up is available.",
        "Jinhsi if she misses must wait.",
        "Jinhsi unless interrupted can use her skill.",
        "Jinhsi when interrupted must wait.",
        "Jinhsi only attacks once.",
        "Jinhsi no longer attacks.",
        "Go Jinhsi, use the skill.",
        "If-Jinhsi misses, wait.",
    ],
)
def test_confirmed_entity_cannot_swallow_neighboring_grammar(source, tmp_path):
    result = normalize_en_entities(
        source, glossary={"Jinhsi": "今汐"}, data_dir=str(tmp_path),
    )
    assert result.text == source
    assert result.canonical == ("Jinhsi",)
    assert "unique-similarity-canonicalized" not in result.reason


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("jin Gran is here", "Jingran is here"),
        ("Ching Xiao is here", "Ching Xiao is here"),
        ("Open the gate, not the Strider Gate.", "Open the gate, not the Stridergate."),
    ],
)
def test_exact_split_recovers_but_unconfirmed_edit_distance_does_not(source, expected, tmp_path):
    result = normalize_en_entities(
        source,
        glossary={"Jingran": "景燃", "Qingxiao": "清宵", "Stridergate": "隧门"},
        data_dir=str(tmp_path),
    )
    assert result.text == expected


def test_registered_nonexact_split_alias_preserves_possessive(tmp_path):
    import json
    (tmp_path/'asr_corrections_en.json').write_text(
        json.dumps({'Ching Xiao':'Qingxiao'}), encoding='utf-8')
    result = normalize_en_entities("Ching Xiao's story", glossary=GLOSSARY,
                                   data_dir=str(tmp_path))
    assert result.text == "Qingxiao's story"
    assert result.canonical == ('Qingxiao',)

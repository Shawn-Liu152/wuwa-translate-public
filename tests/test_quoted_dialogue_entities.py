"""Quotes are dialogue punctuation, not proof of a newly invented name."""
import pytest
from pipeline.preprocess.source_arbitration import (
    ArbitrationKnowledge, ArbitratedUnit, detect_hallucinated_entities,
)


def unit(source):
    return ArbitratedUnit(key='synthetic', start_ms=0, end_ms=6000,
        source_language='en', canonical_source_text=source,
        primary_evidence=source, source_decision='canonical_english', source_confidence=1.0)


@pytest.mark.parametrize('source,target', [
    ("He said 'I can't go', not 'I won't go'.", '他说的是“我去不了”，不是“我不去”'),
    ("She said 'open the gate'.", '她说“开门”'),
    ("It says 'mission complete'.", '上面写着“任务完成”'),
    ("Rulah said 'I can't go'.", '那个人说“我去不了”'),
])
def test_quoted_ordinary_dialogue_is_not_a_hallucinated_entity(source,target):
    knowledge=ArbitrationKnowledge(source_language='en')
    assert detect_hallucinated_entities(target,unit(source),knowledge) == []


def test_quoted_unknown_transliteration_is_still_reported():
    knowledge=ArbitrationKnowledge(source_language='en')
    assert detect_hallucinated_entities('他叫“泽尔卡恩”',unit('He is here.'),knowledge) == ['泽尔卡恩']


def test_quoted_confirmed_term_is_not_reported():
    knowledge=ArbitrationKnowledge(source_language='en')
    knowledge.source_to_target['Changli']='长离'
    knowledge.known_target_terms.add('长离')
    assert detect_hallucinated_entities('他说“长离”来了',unit('Changli is here.'),knowledge) == []

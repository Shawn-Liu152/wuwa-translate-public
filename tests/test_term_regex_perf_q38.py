"""Preserve exact matching while avoiding regex-cache churn across glossary passes."""
import re

import pytest

import pipeline.entity_resolution as entities
import pipeline.preprocess.glossary as glossary


@pytest.mark.parametrize('source,text,expected', [
    ('Echo', 'echo Echoes preEcho Echo_ Echo1 1Echo éEchoé', ['echo','Echo','Echo']),
    ('Tower of Adversity', 'Tower\tof  Adversity', ['Tower\tof  Adversity']),
    ('A+B', 'A+B AAB XA+B A+BX', ['A+B']),
    ("Verina's", "Verina's verina’S Verina's2", ["Verina's"]),
    ('Kestrel', 'Kestrel KESTREL', ['Kestrel','KESTREL']),
])
def test_glossary_pattern_preserves_production_boundaries(source,text,expected):
    pattern = glossary._english_term_pattern(source)
    assert [m.group() for m in pattern.finditer(text)] == expected


def test_entity_spaces_remain_literal_and_targets_are_not_cached():
    pattern = entities._english_term_pattern('Tower of Adversity')
    assert pattern.search('Tower of Adversity')
    assert not pattern.search('Tower  of Adversity')
    first = entities.resolve_entity_candidates('Aster', {'Aster':'甲'}, source_language='en')
    second = entities.resolve_entity_candidates('Aster', {'Aster':'乙'}, source_language='en')
    assert first[0]['official_target']=='甲'
    assert second[0]['official_target']=='乙'


@pytest.mark.parametrize('module', [glossary, entities])
def test_compilation_is_reused_when_stdlib_cache_is_evicted(module, monkeypatch):
    module._english_term_pattern.cache_clear()
    original = re._compiler.compile
    calls=[]
    def counted(pattern, flags=0):
        calls.append(pattern)
        return original(pattern,flags)
    monkeypatch.setattr(re._compiler,'compile',counted)
    names=[f'FixtureTerm{i}' for i in range(650)]
    expected=None
    for _ in range(2):
        re.purge()
        found=[module._english_term_pattern(term).search(term).group() for term in names]
        if expected is None: expected=found
        assert found==expected
    assert len(calls)==len(names)


@pytest.mark.parametrize('module', [glossary, entities])
def test_cache_has_a_hard_size_bound_and_eviction_keeps_semantics(module):
    module._english_term_pattern.cache_clear()
    assert module._english_term_pattern.cache_info().maxsize==1024
    for index in range(1100):
        module._english_term_pattern(f'FixtureTerm{index}')
    assert module._english_term_pattern.cache_info().currsize==1024
    assert module._english_term_pattern('FixtureTerm0').search('FixtureTerm0')


def test_cached_patterns_do_not_retain_old_database_targets(tmp_path):
    database = glossary.GlossaryDB(str(tmp_path/'synthetic.sqlite'))
    database.insert('Aster','甲',game='one',category='system')
    database.insert('Aster','乙',game='two',category='system')
    assert database.extract_from_text('Aster',game='one')=={'Aster':'甲'}
    assert database.extract_from_text('Aster',game='two')=={'Aster':'乙'}
    database.update('Aster','Aster','丙',game='two',category='system')
    assert database.extract_from_text('Aster',game='two')=={'Aster':'丙'}
    database.delete('Aster',game='two')
    assert database.extract_from_text('Aster',game='two')=={}
    assert database.extract_from_text('Aster',game='one')=={'Aster':'甲'}
    database.close()

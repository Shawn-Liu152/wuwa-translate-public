"""q31 entity tests: copy into the isolated candidate before running pytest.

These assertions classify source evidence only. They neither validate a Chinese
translation nor grant permission to clear existing review risks.
"""
import pytest

from pipeline.entity_resolution import resolve_entity_candidates


CONTEXTUAL = 'contextual-ordinary-v1'
LEGACY = 'legacy-title-case-v1'


def discover(text, terms=None, policy=CONTEXTUAL):
    return resolve_entity_candidates(
        text, terms or {}, source_language='en', policy=policy)


@pytest.mark.parametrize('text,surface,span', [
    # Observed phrase; suffix is synthetic and carries no translation gold.
    ('Barrel through enemies and obstacles.', 'Barrel', 'Barrel through enemies'),
    ('Barrel through obstacles.', 'Barrel', 'Barrel through obstacles'),
    ('Plow through enemies.', 'Plow', 'Plow through enemies'),
    ('Plow through obstacles.', 'Plow', 'Plow through obstacles'),
    ('Please Barrel through enemies.', 'Barrel', 'Barrel through enemies'),
])
def test_action_phrase_has_exact_local_exclusion(text, surface, span):
    entries = discover(text)
    entry = next(e for e in entries if e['surface'] == surface)
    assert entry['classification'] == 'ordinary_expression'
    assert entry['source_span'] == span
    assert entry['source_span'] in text
    assert entry['evidence'].startswith('ordinary_source_phrase:')
    assert not entry.get('risk')
    assert entry['requires_review'] is False
    assert entry['review_required'] is False
    assert entry['auto_replace'] is False
    assert not entry.get('canonical_target')
    assert not entry.get('official_target')


@pytest.mark.parametrize('text,surface', [
    ('Barrel arrived.', 'Barrel'),
    ('Plow arrived.', 'Plow'),
    ('A visitor named Barrel through enemies appeared.', 'Barrel'),
    ('A visitor called Plow through obstacles appeared.', 'Plow'),
    ('My name is Barrel through enemies.', 'Barrel'),
    ('A visitor was introduced as Barrel through enemies.', 'Barrel'),
    ('Barrel through enemies, then ask Barrel.', 'Barrel'),
    ('Plow through obstacles, then ask Plow.', 'Plow'),
    ('Barrel Through Enemies arrived.', 'Barrel Through Enemies'),
    ('Barrel through Enemies arrived.', 'Barrel'),
    ('Plow Through Obstacles arrived.', 'Plow Through Obstacles'),
    ('Barrel through enemieship.', 'Barrel'),
    ('Barrel through the gate.', 'Barrel'),
])
def test_name_or_ambiguous_context_keeps_unknown_review(text, surface):
    entries = discover(text)
    entry = next(e for e in entries if e['surface'] == surface)
    assert entry['classification'] == 'possible_entity'
    assert entry['risk'] == 'unknown_entity'
    assert entry['requires_review'] is True
    assert entry['review_required'] is True
    assert entry['auto_replace'] is False
    assert not any(e['classification'] == 'ordinary_expression' for e in entries)


@pytest.mark.parametrize('text,terms,surface', [
    ('Barrel through enemies.', {'Barrel': '已确认角色'}, 'Barrel'),
    ('Plow through obstacles.', {'Plow': '已确认角色'}, 'Plow'),
    ('Barrel through enemies.', {'Barrel through enemies': '已确认称号'},
     'Barrel through enemies'),
])
def test_official_match_is_never_downgraded(text, terms, surface):
    entries = discover(text, terms)
    entry = next(e for e in entries if e['surface'] == surface)
    assert entry['classification'] == 'known_entity'
    assert entry['evidence'] == 'glossary_exact'
    assert entry['official_target'] == terms[surface]
    assert not any(e['classification'] == 'ordinary_expression' for e in entries)


def test_local_exclusion_does_not_suppress_other_unknown_name():
    entries = discover('Barrel through enemies with Rulah.')
    assert any(e['surface'] == 'Barrel' and
               e['classification'] == 'ordinary_expression' for e in entries)
    unknown = next(e for e in entries if e['surface'] == 'Rulah')
    assert unknown['classification'] == 'possible_entity'
    assert unknown['risk'] == 'unknown_entity'
    assert unknown['review_required'] is True


@pytest.mark.parametrize('text,surface', [
    ('Barrel through enemies.', 'Barrel'),
    ('Plow through obstacles.', 'Plow'),
])
def test_legacy_default_and_explicit_result_stay_unknown(text, surface):
    default = resolve_entity_candidates(text, {}, source_language='en')
    assert discover(text, policy=LEGACY) == default
    assert default[0]['surface'] == surface
    assert default[0]['classification'] == 'possible_entity'
    assert default[0]['risk'] == 'unknown_entity'
    assert default[0]['review_required'] is True

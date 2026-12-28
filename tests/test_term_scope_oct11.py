"""Observed word-sense regressions, not a new quality holdout."""
import pytest
from pipeline.parser.srt_parser import Subtitle
from pipeline.translate.prompt_builder import load_prompt_builder
from pipeline.translate.term_senses import scoped_term_hints, unscoped_game_terms
from pipeline.translate.term_senses import source_phrase_guidance


@pytest.mark.parametrize('source', ['A Blade.', 'The sharp Blade with you.',
    'Blades flashed in the night.', 'This axe does not look like a blade.'])
def test_blade_is_not_a_weapon_category_without_local_evidence(source):
    assert scoped_term_hints(source, {'Blade': '长刃'}) == {}


@pytest.mark.parametrize('source', ['Weapon type: Blade', 'She uses the Blade weapon class.'])
def test_explicit_blade_class_keeps_registry_mapping(source):
    assert scoped_term_hints(source, {'Blade': '长刃'}) == {'Blade': '长刃'}


def test_same_id_class_and_ordinary_blade_cannot_share_one_binding():
    source = 'Weapon class: Blade, but it does not look like a blade.'
    assert 'Blade' not in scoped_term_hints(source, {'Blade': '长刃'})


def test_word_boundaries_and_longest_registered_phrase():
    terms = {'Blade': '长刃', 'Broadblade': '重剑', 'Dark Tide': '黑潮', 'Tide': '黑潮'}
    assert 'Blade' not in scoped_term_hints('Broadblade weapon type', terms)
    assert 'Tide' not in scoped_term_hints('The Dark Tide arrives.', terms)
    hints = scoped_term_hints('Dark Tide and the tide of fortune.', terms)
    assert hints['Dark Tide'] == '黑潮'
    assert 'Tide' not in hints


def test_external_polyseme_mapping_not_global_and_no_invented_title():
    terms = {'Tide': '黑潮', 'Works': '生效', 'Blade': '长刃', 'Augusta': '奥古斯塔'}
    assert unscoped_game_terms(terms) == {'Augusta': '奥古斯塔'}
    assert 'Works' not in scoped_term_hints('Unlimited Blade works.', terms)
    assert scoped_term_hints('"She carries a blade."', {'Blade': '长刃'}) == {}


def test_quoted_phrase_works_is_advisory_and_not_ordinary_verb():
    assert any('works可能是名词' in hint for hint in source_phrase_guidance('"Unlimited Blade works"'))
    assert not any('works可能是名词' in hint for hint in source_phrase_guidance('"Her blade works"'))
    assert not any('works可能是名词' in hint for hint in source_phrase_guidance('Her blade works well.'))
    assert not any('works可能是名词' in hint for hint in source_phrase_guidance('"Unlimited Blade works"', scope_layout='source-local-v1'))


def test_semantic_notes_are_versioned_exact_and_bounded(monkeypatch):
    import pipeline.translate.semantic_guidance as guidance
    monkeypatch.setattr(guidance, 'source_semantic_guidance', lambda *args, **kwargs: [
        {'source_span': 'you have seen', 'explanation': f'bounded-note-{i}'} for i in range(8)])
    builder = load_prompt_builder()
    rows = [Subtitle(1, '00:00:00,000', '00:00:01,000', 'Something you have seen.')]
    prompt = builder.build(rows)
    assert sum(f'bounded-note-{i}' in prompt for i in range(8)) == 4
    builder.term_scope_layout = 'source-local-v1'
    assert 'bounded-note-' not in builder.build(rows)


@pytest.mark.parametrize('layout', ['source-local-v1', 'legacy-global-v1'])
def test_old_paid_scope_prompt_keeps_original_polyseme_injection(layout):
    builder = load_prompt_builder()
    builder.term_scope_layout = layout
    source = Subtitle(1, '00:00:00,000', '00:00:01,000', 'The sharp Blade with you.')
    prompt = builder.build([source], {'Blade': '长刃'})
    assert '  Blade = 长刃' in prompt
    assert 'Blade = 刀刃' not in prompt


def test_v2_scope_suppresses_all_cross_id_locks_and_is_read_only():
    builder = load_prompt_builder()
    builder.term_scope_layout = 'source-local-v2'
    terms = {'Blade': '长刃', 'Augusta': '奥古斯塔'}
    before = dict(terms)
    rows = [Subtitle(i, '00:00:00,000', '00:00:01,000', text) for i, text in
            [(1, 'The sharp Blade with you.'), (2, 'Weapon class: Blade')]]
    prompt = builder.build(rows, terms, full_glossary=terms, established_terms=terms,
        global_context={'known_terms': terms, 'entities': list(terms.values())})
    assert '参考 ID=1：blade须按完整短语判断' in prompt
    assert '参考 ID=2：Blade = 长刃' in prompt
    assert '  Blade = 长刃' not in prompt
    assert '已识别实体: 奥古斯塔' in prompt
    assert terms == before


@pytest.mark.parametrize('ordinary', ['刀刃', '剑', '刀', '利刃'])
def test_risk_and_candidate_gate_share_current_blade_sense(ordinary):
    from pipeline.candidates import EnglishCandidate
    from pipeline.risk_queue import build_risk_queue
    from pipeline.long_video import _evaluate_round_two_decision
    from tests.test_round_two_reviewer import _en_item
    source = 'She carries a sharp Blade'
    candidate = EnglishCandidate(key='scope-test', start='00:00:00,000',
        end='00:00:01,000', capcut_en=source, whisper_en=source, source='capcut', flags=[])
    translated = Subtitle(1, '00:00:00,000', '00:00:01,000', '她带着锋利的' + ordinary)
    risks = build_risk_queue([candidate], [translated], {'Blade': '长刃'})
    assert all('term_mismatch' not in item.reasons for item in risks)
    item = _en_item(source_text=source, english=source, translated='她带着锋利的长刃',
        reasons=['term_mismatch'], term_hints={'Blade': '长刃'})
    decision = {'decision': 'replace', 'text': translated.text, 'confidence': 0.95,
        'reason': 'ordinary blade does not assert a weapon category',
        'errors': [{'type': 'terminology', 'severity': 'major', 'source_span': 'Blade',
                    'translation_span': '长刃', 'replacement': ordinary}]}
    result = _evaluate_round_two_decision(item, decision, {'Blade': '长刃'})
    assert result['accepted'] is True
    assert result['text'] == translated.text


@pytest.mark.parametrize('ordinary', ['剑', '利刃'])
def test_round_one_correct_ordinary_blade_does_not_retry(tmp_path, monkeypatch, ordinary):
    from pipeline import main
    from pipeline.translate.llm import TranslateResult
    from tests.test_cancellation import _minimal_pipeline
    _minimal_pipeline(monkeypatch)
    class Glossary:
        def extract_from_text(self, text, game='wuwa', source_language='en'):
            return {'Blade': '长刃'}
        def list_all(self, game='wuwa', source_language='en'):
            return [{'english': 'Blade', 'chinese': '长刃', 'source_term': 'Blade',
                     'target_term': '长刃', 'category': 'weapon'}]
    monkeypatch.setattr(main, 'load_glossary_db', lambda *args, **kwargs: Glossary())
    source = tmp_path / 'source.srt'
    output = tmp_path / 'result.srt'
    source.write_text('1\n00:00:00,000 --> 00:00:01,000\nShe carries a Blade\n', encoding='utf-8')
    calls = []
    class Translator:
        def translate(self, batch, **kwargs):
            calls.append([row.id for row in batch])
            return [TranslateResult(id=row.id, original=row.text, translated='她带着' + ordinary)
                    for row in batch]
    monkeypatch.setattr(main, 'create_translator', lambda **kwargs: Translator())
    assert main.run_pipeline(str(source), str(output), model='test', api_key='synthetic', dedupe=False) == 0
    assert calls == [[1]]

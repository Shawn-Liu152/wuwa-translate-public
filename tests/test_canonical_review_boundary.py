"""Canonical evidence, not raw-source reselection, authorizes replacement."""
import json
import pytest
from pipeline.long_video import _round_two_prompt, _evaluate_round_two_decision, _parse_round_two_response


@pytest.mark.parametrize('language,canonical,raw', [
    ('ko', '문을 닫으세요.', '문을 여세요.'),
    ('ja', 'ドアを閉めてください。', 'ドアを開けてください。'),
])
def test_conflicting_raw_source_cannot_authorize_replacement(language, canonical, raw):
    item = {'subtitle_id':1, 'source_language':language,'source_text':canonical,
            'english':canonical,'primary_evidence':raw,'secondary_evidence':canonical,
            'translated':'请关门','reasons':['semantic_marker_missing'],'term_hints':{}}
    decision = {'decision':'replace','text':'请开门','confidence':1.0,
                'source_span':raw,'reason':f'Use primary evidence {raw} instead of canonical'}
    outcome = _evaluate_round_two_decision(item, decision, {})
    assert outcome['accepted'] is False
    assert outcome['applied'] == 'round1' and outcome['text'] == '请关门'
    assert 'canonical_evidence_invalid' in outcome['validation_reasons']
    prompt = json.loads(_round_two_prompt([item], {}, language))
    assert raw not in json.dumps(prompt['items'], ensure_ascii=False)
    assert 'primary_evidence' not in prompt['items'][0]
    assert '最小补全' not in ' '.join(prompt['rules'])


def test_valid_canonical_short_fix_is_not_globally_blocked():
    item = {'subtitle_id':1,'source_language':'ko','source_text':'문을 닫으세요.',
            'primary_evidence':'문을 여세요.','translated':'请开门',
            'reasons':['semantic_marker_missing'],'term_hints':{}}
    decision = {'decision':'replace','text':'请关门','confidence':1.0,
                'source_span':'닫으세요','reason':'canonical 닫으세요 指关门，Round1把关翻成开',
                'errors':[{'type':'word_sense','severity':'major','source_span':'닫으세요','translation_span':'开','replacement':'关'}]}
    assert _evaluate_round_two_decision(item, decision, {})['accepted'] is True
    decision['errors'][0].pop('source_span')
    rejected = _evaluate_round_two_decision(item, decision, {})
    assert rejected['accepted'] is False and rejected['text'] == '请开门'


def test_response_parser_preserves_canonical_evidence():
    response = {'results':[{'id':1,'decision':'replace','text':'请关门',
                            'confidence':1.0,'source_span':'닫으세요','reason':'canonical evidence'}]}
    assert _parse_round_two_response(json.dumps(response), {1})[1]['source_span'] == '닫으세요'


@pytest.mark.parametrize('reasons', [['unknown_entity:エチルック', 'kana_residue'], ['kana_residue']])
def test_unknown_kana_name_cannot_create_unverified_chinese_transliteration(reasons):
    item = {'subtitle_id':1, 'source_language':'ja',
            'source_text':'エチルック、何ですか。', 'translated':'エチルック是什么鬼啊',
            'reasons':reasons, 'term_hints':{}}
    decision = {'decision':'replace', 'text':'艾奇鲁克是什么鬼啊', 'confidence':1.0,
                'source_span':'エチルック', 'reason':'把未知专名音译为中文'}
    result = _evaluate_round_two_decision(item, decision, {})
    assert result['applied'] == 'round1'
    assert result['text'] == item['translated']
    assert any(reason.startswith('introduced_hallucinated_name:')
               for reason in result['validation_reasons'])

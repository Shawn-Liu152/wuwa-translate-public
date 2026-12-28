"""Source word sense, mixed batches, paid resume, and risk-gate regressions."""
import json
from pathlib import Path

import pytest

from pipeline.parser.srt_parser import Subtitle
from pipeline.translate.prompt_builder import load_prompt_builder
from pipeline.translate.term_senses import scoped_term_hints, unscoped_game_terms


def cue(i, text):
    return Subtitle(i, '00:00:00,000', '00:00:05,000', text)


@pytest.mark.parametrize('text', [
    'She will raise this Sword and blaze through the night.',
    "She's going to forge her Sword right?",
    'The swords magnetized into the air.',
    'This character holds a Sword.',
])
def test_generic_sword_never_becomes_weapon_class(text):
    assert scoped_term_hints(text, {'Sword': '迅刀'}) == {'Sword': '剑'}


@pytest.mark.parametrize('text', [
    'This character uses the Sword weapon type.',
    'Her weapon class is Sword.',
    'Weapon type: Sword',
])
def test_explicit_weapon_class_preserved(text):
    assert scoped_term_hints(text, {'Sword': '迅刀'}) == {'Sword': '迅刀'}


@pytest.mark.parametrize('text', [
    "I'm sorry, guys. I'm so Stun locked. I'm",
    'I am stun-locked watching this trailer.',
    'The enemies stun lock my character.',
    'That costume will stun everyone.',
])
def test_stun_compound_or_ordinary_word_not_split_as_game_term(text):
    assert scoped_term_hints(text, {'Stun': '眩晕'}) == {}


def test_explicit_stun_stat_keeps_game_term():
    assert scoped_term_hints('Stun duration is 3 seconds', {'Stun': '眩晕'}) == {'Stun': '眩晕'}


def test_source_local_prompt_mixed_batch_and_unrelated_background():
    rows = [cue(46, 'She will raise this Sword and blaze through the night.'),
            cue(94, "I'm sorry, guys. I'm so Stun locked. I'm"),
            cue(95, "I'm so locked in."),
            cue(200, 'This character uses the Sword weapon type.'),
            cue(201, 'Stun duration is 3 seconds')]
    builder = load_prompt_builder()
    terms = {'Sword': '迅刀', 'Stun': '眩晕', 'Augusta': '奥古斯塔'}
    prompt = builder.build(rows, terms, established_terms=terms,
                           global_context={'known_terms': terms, 'entities': list(terms.values())})
    assert '参考 ID=46：Sword = 剑' in prompt
    assert '参考 ID=200：Sword = 迅刀' in prompt
    assert '参考 ID=201：Stun = 眩晕' in prompt
    assert '参考 ID=94：Stun = 眩晕' not in prompt
    assert '参考 ID=95：locked in可表示专注' in prompt
    assert '  Sword = 迅刀' not in prompt
    assert '  Stun = 眩晕' not in prompt
    assert '全片已锁定专名: Augusta = 奥古斯塔' in prompt
    assert '已识别实体: 奥古斯塔' in prompt
    assert '3.3 结局' not in prompt


def test_legacy_prompt_retains_paid_layout():
    builder = load_prompt_builder()
    builder.term_scope_layout = 'legacy-global-v1'
    prompt = builder.build([cue(1, 'forge her Sword')], {'Sword':'迅刀'})
    assert '  Sword = 迅刀' in prompt
    assert '3.3 结局' in prompt
    assert '参考 ID=1：Sword = 剑' not in prompt
    assert '逐条词义范围' not in prompt


def test_scope_is_case_safe_and_does_not_mutate_glossary():
    terms = {'sWoRd':'迅刀', 'Stun':'眩晕', 'Changli':'长离'}
    before = dict(terms)
    assert scoped_term_hints('Forge her SWORD', terms)['sWoRd'] == '剑'
    assert unscoped_game_terms(terms) == {'Changli':'长离'}
    assert terms == before


@pytest.mark.parametrize('lang', ['ja', 'ko'])
def test_english_sense_rules_do_not_change_japanese_korean_terms(lang):
    terms = {'剣':'迅刀', '직검':'迅刀', 'スタン':'眩晕', '기절':'眩晕'}
    assert scoped_term_hints('Source', terms, lang) == terms
    assert unscoped_game_terms(terms, lang) == terms


def test_resume_scope_preserved_and_unknown_refused(tmp_path):
    from pipeline.main import _round_one_term_scope
    path = tmp_path / 'manifest.json'
    assert _round_one_term_scope(str(path), False, False) == 'source-local-v2'
    path.write_text(json.dumps({'schema_version':1, 'options':{}}), encoding='utf-8')
    assert _round_one_term_scope(str(path), True, False) == 'legacy-global-v1'
    assert _round_one_term_scope(str(path), True, True) == 'source-local-v2'
    path.write_text(json.dumps({'schema_version':1, 'options':{'prompt_term_scope':'source-local-v1'}}), encoding='utf-8')
    assert _round_one_term_scope(str(path), True, False) == 'source-local-v1'
    path.write_text(json.dumps({'schema_version':1, 'options':{'prompt_term_scope':'source-local-v2'}}), encoding='utf-8')
    assert _round_one_term_scope(str(path), True, False) == 'source-local-v2'
    path.write_text(json.dumps({'schema_version':1, 'options':{'prompt_term_scope':'unknown'}}), encoding='utf-8')
    with pytest.raises(ValueError):
        _round_one_term_scope(str(path), True, False)


def test_task_evidence_overrides_local_sword_only_for_proven_id(monkeypatch):
    import pipeline.task_evidence as evidence
    monkeypatch.setattr(evidence, 'term_evidence_for_cues', lambda *args: {
        1:[{'source':'sword','target':'迅刀','source_quote':'forge Sword','evidence_quote':'explicit evidence'}],
        2:[],
    })
    builder = load_prompt_builder()
    prompt = builder.build([cue(1, 'forge Sword'),cue(2,'forge Sword')], {'Sword':'迅刀'},
                           global_context={'task_evidence':{'synthetic_test':True}})
    assert '[1] sword = 迅刀' in prompt
    assert '参考 ID=1：Sword = 剑' not in prompt
    assert '参考 ID=2：Sword = 剑' in prompt


def test_real_pipeline_legacy_resume_preserves_success_and_scope(tmp_path, monkeypatch):
    from pipeline import main
    from pipeline.translate.llm import TranslateResult
    from tests.test_cancellation import _minimal_pipeline
    _minimal_pipeline(monkeypatch)
    monkeypatch.setattr(main, 'load_prompt_builder', load_prompt_builder)
    source = tmp_path / 'source.srt'
    output = tmp_path / 'output.srt'
    manifest = tmp_path / 'manifest.json'
    source.write_text('1\n00:00:00,000 --> 00:00:01,000\nHello there.\n\n'
                      '2\n00:00:01,000 --> 00:00:02,000\nGoodbye now.\n',encoding='utf-8')
    calls=[]
    class Translator:
        def translate(self, batch, **kwargs):
            calls.append(([r.id for r in batch], kwargs['prompt_builder'].term_scope_layout))
            return [TranslateResult(id=r.id, original=r.text, translated='你好') for r in batch]
    monkeypatch.setattr(main, 'create_translator', lambda **kwargs:Translator())
    args=dict(model='test', api_key='synthetic', batch_size=1, dedupe=False, manifest_path=str(manifest))
    assert main.run_pipeline(str(source), str(output), **args) == 0
    document=json.loads(manifest.read_text(encoding='utf-8'))
    assert document['options']['prompt_term_scope']=='source-local-v2'
    document['options'].pop('prompt_term_scope')
    document['batches']['1']['state']='failed'
    document['batches']['1']['results']=[]
    manifest.write_text(json.dumps(document),encoding='utf-8')
    calls.clear()
    assert main.run_pipeline(str(source),str(output),resume=True,**args)==0
    assert calls==[([2],'legacy-global-v1')]
    assert 'prompt_term_scope' not in json.loads(manifest.read_text(encoding='utf-8'))['options']


def test_candidate_gate_keeps_task_confirmed_class_with_case_variant():
    from pipeline.long_video import _evaluate_round_two_decision
    from tests.test_round_two_reviewer import _en_item
    item = _en_item(source_text='forge Sword 2 times', english='forge Sword 2 times',
        translated='锻造迅刀3次', term_hints={'Sword':'剑', 'sword':'迅刀'},
        task_term_evidence=[{'source':'sword','target':'迅刀'}])
    decision = {'decision':'replace', 'text':'锻造迅刀2次', 'confidence':0.95,
        'reason':'correct the explicit number', 'errors':[{'type':'number','severity':'major',
        'source_span':'2','translation_span':'3','replacement':'2'}]}
    result = _evaluate_round_two_decision(item,decision,{'Sword':'迅刀'})
    assert result['accepted'] is True
    assert result['text']=='锻造迅刀2次'


def test_risk_and_candidate_gate_agree_on_ordinary_sword():
    from pipeline.candidates import EnglishCandidate
    from pipeline.risk_queue import build_risk_queue
    from pipeline.long_video import _evaluate_round_two_decision
    from tests.test_round_two_reviewer import _en_item
    source='She will forge her Sword'
    candidate=EnglishCandidate(key='test',start='00:00:00,000',end='00:00:05,000',
        capcut_en=source,whisper_en=source,source='capcut',flags=[])
    risks=build_risk_queue([candidate],[cue(1,'她要锻造自己的剑')],{'Sword':'迅刀'})
    assert all('term_mismatch' not in item.reasons for item in risks)
    item=_en_item(source_text=source,english=source,translated='她要锻造自己的迅刀',
        reasons=['term_mismatch'],term_hints={'Sword':'迅刀'})
    decision={'decision':'replace','text':'她要锻造自己的剑','confidence':0.95,
        'reason':'ordinary sword rather than a weapon class',
        'errors':[{'type':'terminology','severity':'major','source_span':'Sword',
                   'translation_span':'迅刀','replacement':'剑'}]}
    result=_evaluate_round_two_decision(item,decision,{'Sword':'迅刀'})
    assert result['accepted'] is True
    assert result['text']=='她要锻造自己的剑'

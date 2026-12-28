"""Synthetic q24 source-evidenced retry and entity contracts; no network."""
import json

import pytest

from pipeline import main
from pipeline.entity_resolution import resolve_entity_candidates
from pipeline.postprocess.validate import check_english_residual
from tests.test_retry_policy_q21 import _setup


NEW_ENTITY = 'contextual-ordinary-v1'
OLD_ENTITY = 'legacy-title-case-v1'
NEW_RETRY = 'source-unknown-name-v1'


def test_unknown_name_is_kept_once_without_hiding_residual(tmp_path, monkeypatch):
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch,
        'Len arrives now.', [], ['Len 现在来了'])
    assert main.run_pipeline(str(src), str(out), **args) == 0
    assert calls == [[1]]
    doc = json.loads(manifest.read_text(encoding='utf-8'))
    assert doc['options']['residual_retry_policy'] == NEW_RETRY
    assert doc['options']['entity_discovery_policy'] == NEW_ENTITY
    event = next(e for e in doc['batches']['0']['validation_events']
                 if e['kind'] == 'source_unknown_residual_deferred')
    assert event['detail']['id'] == 1
    assert event['detail']['source_spans'] == ['Len']
    assert event['detail']['review_required'] is True
    assert check_english_residual('Len 现在来了', source_text='Len arrives now.') == (True, ['Len'])


@pytest.mark.parametrize('source,first,second,rows', [
    ('Len arrives now.', 'Len arrives', 'Len 来了', []),
    ('Lenny arrives now.', 'Len 来了', '那位来了', []),
    ('A visitor arrives now.', 'Len 来了', '访客来了', []),
    ('Len arrives now.', 'Len 来了', '确认名来了', [('Len','确认名','character')]),
])
def test_ordinary_invented_substring_or_confirmed_residual_still_retries(
        tmp_path,monkeypatch,source,first,second,rows):
    src, out, manifest, calls, args = _setup(tmp_path,monkeypatch,source,rows,[first,second])
    assert main.run_pipeline(str(src),str(out),**args) == 0
    assert len(calls) == 2


def test_old_unfinished_manifest_keeps_three_attempt_residual_rule(tmp_path,monkeypatch):
    src,out,manifest,calls,args=_setup(tmp_path,monkeypatch,'Len arrives now.',[],['来了'])
    assert main.run_pipeline(str(src),str(out),**args)==0
    doc=json.loads(manifest.read_text(encoding='utf-8'))
    for key in ('residual_retry_policy','entity_discovery_policy','tm_match_policy'):
        doc['options'].pop(key,None)
    doc['batches']['0'].update(state='failed',results=[])
    manifest.write_text(json.dumps(doc),encoding='utf-8')
    calls.clear()
    # Replace only the synthetic provider; all pipeline validation remains real.
    from pipeline.translate.llm import TranslateResult
    class Translator:
        def translate(self,batch,**kwargs):
            calls.append([s.id for s in batch])
            return [TranslateResult(id=s.id,original=s.text,translated='Len 来了') for s in batch]
    monkeypatch.setattr(main,'create_translator',lambda **kw:Translator())
    assert main.run_pipeline(str(src),str(out),resume=True,**args)==0
    assert calls==[[1],[1],[1]]
    assert 'residual_retry_policy' not in json.loads(manifest.read_text(encoding='utf-8'))['options']


@pytest.mark.parametrize('text,surface',[
    ('Please Hang on.','Hang'),('Swords and bows and stuff.','Swords'),
    ('Colors everywhere.','Colors'),('Pew, pew, pew is adorable.','Pew'),
    ('Purple eyes look beautiful.','Purple'),
])
def test_ordinary_expression_has_local_exclusion_evidence(text,surface):
    discoveries=resolve_entity_candidates(text,{},source_language='en',policy=NEW_ENTITY)
    assert not any(e.get('classification')=='possible_entity' and e['surface']==surface for e in discoveries)
    exclusion=next(e for e in discoveries if e.get('classification')=='ordinary_expression')
    assert exclusion['source_span'] in text
    assert surface in exclusion['source_span']
    assert exclusion['review_required'] is False
    assert exclusion['auto_replace'] is False
    assert exclusion['evidence'].startswith('ordinary_source_phrase:')


@pytest.mark.parametrize('text,expected',[
    ('My name is Colors everywhere.','Colors'),('Pew arrived.','Pew'),
    ('A visitor named Purple eyes appeared.','Purple'),('Len arrives.','Len'),
    ('Cobalt Veil arrived.','Cobalt Veil'),
])
def test_identity_context_and_unknown_names_stay_required(text,expected):
    discoveries=resolve_entity_candidates(text,{},source_language='en',policy=NEW_ENTITY)
    assert any(e.get('classification')=='possible_entity' and e['surface']==expected
               and e['review_required'] for e in discoveries)


def test_legacy_entity_discovery_keeps_its_exact_old_result():
    before=resolve_entity_candidates('Colors everywhere.',{},source_language='en')
    assert resolve_entity_candidates('Colors everywhere.',{},source_language='en',policy=OLD_ENTITY)==before
    assert before[0]['classification']=='possible_entity'


@pytest.mark.parametrize('key',['residual_retry_policy','entity_discovery_policy'])
def test_rebase_cannot_change_source_or_residual_policy(tmp_path,key):
    src=tmp_path/'synthetic.srt';src.write_text('synthetic',encoding='utf-8')
    current=NEW_RETRY if key=='residual_retry_policy' else NEW_ENTITY
    with pytest.raises(ValueError,match='策略'):
        main._rebase_round_one_manifest({'options':{},'entries':[],'batches':{}},str(src),{key:current},[],[])


def test_dispatch_is_durable_before_provider_call(tmp_path,monkeypatch):
    src,out,manifest,calls,args=_setup(tmp_path,monkeypatch,'Len arrives.',[],['来了'])
    from pipeline.translate.llm import TranslateResult
    class Translator:
        def translate(self,batch,**kwargs):
            doc=json.loads(manifest.read_text(encoding='utf-8'))
            assert doc['batches']['0']['state']=='running'
            assert doc['batches']['0']['attempts']>=1
            return [TranslateResult(id=s.id,original=s.text,translated='来了') for s in batch]
    monkeypatch.setattr(main,'create_translator',lambda **kw:Translator())
    assert main.run_pipeline(str(src),str(out),**args)==0

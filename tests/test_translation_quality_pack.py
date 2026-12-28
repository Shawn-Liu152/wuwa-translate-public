"""Synthetic evaluation must preserve identity and never report human accuracy."""
import json
import hashlib
from pathlib import Path
import pytest


def pack(tmp_path, cases):
    path=tmp_path/'synthetic.json'
    path.write_text(json.dumps({'schema_version':1,'synthetic_only':True,'human_gold':False,'cases':cases}),encoding='utf-8')
    return path


def case(case_id='holdout-en-01', source='Spend 7 pulls, not 9.'):
    return {'id':case_id,'language':'en','source':source,'tags':['negation'],'meaning_notes':'保留抽数和否定；机器生成未审核'}


def test_loader_preserves_case_identity_and_unreviewed_provenance(tmp_path):
    from pipeline.translation_quality import load_quality_pack
    rows=load_quality_pack(pack(tmp_path,[case()]))
    assert rows[0]['id']=='holdout-en-01'
    assert rows[0]['source']=='Spend 7 pulls, not 9.'
    assert rows[0]['human_gold'] is False


@pytest.mark.parametrize('rows', [
    [case(),case(source='Use 3 pulls.')],
    [case(),case('holdout-en-02','spend 7 pulls not 9')],
    [case(source='')],
    [{**case(),'language':'fr'}],
])
def test_loader_rejects_duplicate_identity_source_or_invalid_case(tmp_path,rows):
    from pipeline.translation_quality import load_quality_pack
    with pytest.raises(ValueError):
        load_quality_pack(pack(tmp_path,rows))


@pytest.mark.parametrize('field,value',[('synthetic_only',False),('human_gold',True)])
def test_loader_does_not_accept_real_or_claimed_human_gold(tmp_path,field,value):
    from pipeline.translation_quality import load_quality_pack
    path=pack(tmp_path,[case()])
    payload=json.loads(path.read_text(encoding='utf-8'))
    payload[field]=value
    path.write_text(json.dumps(payload),encoding='utf-8')
    with pytest.raises(ValueError):
        load_quality_pack(path)


def test_comparison_aligns_ids_and_reports_new_flags_without_human_accuracy():
    from pipeline.translation_quality import compare_quality_outputs
    rows=[case('a'),case('b','Use 2 pulls.')]
    before=[{'case_id':'b','translation':'用2抽'},{'case_id':'a','translation':'用7抽，别用9抽'}]
    after=[{'case_id':'a','translation':'用7抽，别用8抽'},{'case_id':'b','translation':'用2抽'}]
    report=compare_quality_outputs(rows,before,after)
    assert report['quality_accuracy'] is None
    assert report['human_gold'] is False
    assert report['summary']['new_machine_flag_cases']==1
    assert report['rows'][0]['case_id']=='a'
    assert 'number_mismatch' in report['rows'][0]['candidate_flags']


@pytest.mark.parametrize('outputs',[
    [{'case_id':'a','translation':'用7抽，别用9抽'}],
    [{'case_id':'a','translation':'用7抽，别用9抽'},{'case_id':'a','translation':'重复'}],
    [{'case_id':'a','translation':'用7抽，别用9抽'},{'case_id':'c','translation':'未知'}],
])
def test_comparison_rejects_missing_duplicate_or_extra_result_identity(outputs):
    from pipeline.translation_quality import compare_quality_outputs
    rows=[case('a'),case('b','Use 2 pulls.')]
    with pytest.raises(ValueError):
        compare_quality_outputs(rows,outputs,outputs)


def test_empty_output_and_unobserved_number_are_not_counted_as_success():
    from pipeline.translation_quality import compare_quality_outputs
    rows=[case('a'),case('b','Use 2 pulls.')]
    before=[{'case_id':'a','translation':'用7抽，别用9抽'},{'case_id':'b','translation':'用2抽'}]
    after=[{'case_id':'a','translation':''},{'case_id':'b','translation':'抽一下'}]
    report=compare_quality_outputs(rows,before,after)
    assert 'empty_translation' in report['rows'][0]['candidate_flags']
    assert 'number_not_observable' in report['rows'][1]['candidate_flags']
    assert report['summary']['new_machine_flag_cases']==2


def test_word_number_to_digits_is_not_claimed_as_numeric_mismatch():
    from pipeline.translation_quality import compare_quality_outputs
    rows=[case('a','I got her on my twentieth pull.')]
    outputs=[{'case_id':'a','translation':'我第20抽抽到了她'}]
    report=compare_quality_outputs(rows,outputs,outputs)
    assert report['rows'][0]['candidate_flags']==[]


def test_frozen_pack_checksum_rejects_changes_before_comparison(tmp_path):
    from pipeline.translation_quality import verify_quality_manifest
    path=pack(tmp_path,[case()])
    manifest=tmp_path/'manifest.json'
    manifest.write_text(json.dumps({'synthetic_only':True,'human_gold':False,
        'files_sha256':{path.name:hashlib.sha256(path.read_bytes()).hexdigest()}}),encoding='utf-8')
    verify_quality_manifest(manifest)
    path.write_text(path.read_text(encoding='utf-8')+' ',encoding='utf-8')
    with pytest.raises(ValueError):
        verify_quality_manifest(manifest)


@pytest.mark.parametrize('change',[
    {'status':'incomplete'}, {'errors':[{'type':'TimeoutError'}]}, {'human_gold':True},
])
def test_incomplete_or_wrong_provenance_model_run_is_rejected(tmp_path,change):
    from pipeline.translation_quality import load_quality_outputs
    path=tmp_path/'results.json'
    path.write_text(json.dumps({'schema_version':1,'synthetic_only':True,'human_gold':False,
        'status':'complete','errors':[],'rows':[{'case_id':'a','translation':'用7抽'}],**change}),encoding='utf-8')
    with pytest.raises(ValueError):
        load_quality_outputs(path)


def test_teaching_examples_are_not_holdout_sources_or_human_gold():
    from pipeline.translation_quality import load_quality_pack, normalized_quality_source, verify_quality_manifest
    root=Path(__file__).resolve().parents[1]
    fixtures=root/'tests/fixtures/translation_quality_v1'
    verify_quality_manifest(fixtures/'manifest.json')
    holdout=[]
    for pack_root in (root/'tests/fixtures').glob('translation_quality_v*'):
        verify_quality_manifest(pack_root/'manifest.json')
        holdout.extend(load_quality_pack(pack_root/'holdout.json'))
    teaching=json.loads((fixtures/'teaching_manifest.json').read_text(encoding='utf-8'))
    assert teaching['human_gold'] is False
    assert teaching['authorship']=='machine-authored/unreviewed'
    assert teaching['holdout_used_for_prompt_tuning'] is False
    held={(row['language'],normalized_quality_source(row['source'])) for row in holdout}
    for example in teaching['examples']:
        assert (example['language'],normalized_quality_source(example['source'])) not in held
    for language in ('en','ja','ko'):
        prompt=fixtures/f'templates/{language}-zh-CN.txt'
        assert hashlib.sha256(prompt.read_bytes()).hexdigest()==teaching['template_sha256'][language]
        normalized_prompt=normalized_quality_source(prompt.read_text(encoding='utf-8'))
        assert all(normalized_quality_source(row['source']) not in normalized_prompt for row in holdout if row['language']==language)


@pytest.mark.parametrize('field,value',[('model','other-model'),('temperature',0.8),('batch_size',16),('thinking',True),('pack_sha256','other-pack')])
def test_comparison_rejects_different_model_parameters_or_pack(field,value):
    from pipeline.translation_quality import validate_quality_run_pair
    run={'model':'deepseek-v4.1-flash','temperature':0.3,'batch_size':8,'thinking':False,'pack_sha256':'frozen'}
    with pytest.raises(ValueError):
        validate_quality_run_pair(run,{**run,field:value},'frozen')

import json
import pytest
from pipeline.parser.srt_parser import Subtitle
from pipeline.translate.context_evidence import build_context_evidence, format_context_evidence
from pipeline.translate.review_evidence import validate_review_evidence


def sub(i, text):
    return Subtitle(i, '00:00:00,000', '00:00:04,000', text)


@pytest.mark.parametrize('lang,fact,target,anchor', [
    ('en', 'Mira is a woman.', 'Mira is waiting.', 'Mira'),
    ('ja', 'ミラは女性です。', 'ミラが待っている。', 'ミラ'),
    ('ko', '미라는 여자입니다.', '미라가 기다려요.', '미라'),
    ('en', 'Here, window means the glass window.', 'Close the window.', 'window'),
    ('ja', 'ここで窓とはガラスの窓を意味する。', '窓を閉めて。', '窓'),
    ('ko', '여기서 창은 유리창을 뜻해요.', '창을 닫아 주세요.', '창'),
])
def test_exact_cross_cue_fact(lang, fact, target, anchor):
    rows = [sub(7, fact), sub(20, target)]
    evidence = build_context_evidence([rows[1]], rows, lang)[20]
    supported = evidence['supported']
    assert supported and supported[0]['anchor'] == anchor
    assert supported[0]['source_id'] == 7
    assert supported[0]['source_span'] in fact
    assert len(supported[0]['source_sha256']) == 64
    assert '[7]' in format_context_evidence({20: evidence})


@pytest.mark.parametrize('lang,fact,target', [
    ('en', 'Mira is a woman.', 'They are waiting.'),
    ('ja', 'ミラは女性です。', 'あの人が待っている。'),
    ('ko', '미라는 여자입니다.', '그 사람이 기다려요.'),
])
def test_nearest_person_is_not_proven_pronoun_link(lang, fact, target):
    rows = [sub(1, fact), sub(2, target)]
    evidence = build_context_evidence([rows[1]], rows, lang)[2]
    assert not evidence['supported']
    assert evidence['unresolved']


def test_conflict_and_negation_do_not_assert_gender():
    rows = [sub(1, 'Mira is a woman.'), sub(2, 'Mira is a man.'), sub(3, 'Mira is waiting.')]
    evidence = build_context_evidence([rows[-1]], rows, 'en')[3]
    assert not evidence['supported'] and evidence['unresolved']
    rows = [sub(1, 'Mira is not a woman.'), sub(2, 'Mira is waiting.')]
    assert not build_context_evidence([rows[-1]], rows, 'en')[2]['supported']


def test_duplicate_and_stale_ids_refused():
    with pytest.raises(ValueError):
        build_context_evidence([sub(2, 'Old')], [sub(2, 'New')], 'en')
    with pytest.raises(ValueError):
        build_context_evidence([sub(1, 'A')], [sub(1, 'A'), sub(1, 'B')], 'en')


@pytest.mark.parametrize('claim', ['Mira is a woman?', 'If Mira is a woman.', 'It is false that Mira is a woman.', 'He said "Mira is a woman."'])
def test_quoted_question_or_conditional_is_not_affirmative(claim):
    rows = [sub(1,claim),sub(2,'Mira is waiting.')]
    assert not build_context_evidence([rows[1]],rows,'en')[2]['supported']


def test_named_reference_is_supported_and_kinship_remains_manual():
    rows = [sub(1,"By 'they', I mean Mira."),sub(2,'They are waiting.')]
    fact = build_context_evidence([rows[1]],rows,'en')[2]['supported'][0]
    assert fact['kind'] == 'reference'
    assert fact['target_span'] == 'They'
    from pipeline.translate.context_evidence import context_resolution_unverified
    assert context_resolution_unverified('Her sister is here.', '她姐姐来了', {}, 'en')


def test_explicit_single_person_reference_does_not_authorize_plural():
    from pipeline.translate.context_evidence import context_resolution_unverified
    rows = [sub(1,"By 'they', I mean Mira."), sub(2,'They are waiting.')]
    evidence = build_context_evidence([rows[1]],rows,'en')[2]
    assert context_resolution_unverified(rows[1].text,'他们在等着',evidence,'en')
    assert not context_resolution_unverified(rows[1].text,'米拉在等着',evidence,'en')


def test_explicit_literal_definition_does_not_require_glossary_entry():
    from pipeline.translate.context_evidence import context_term_bindings
    rows = [sub(1,'Here, window means the glass window.'),sub(2,'Close the window.')]
    evidence = build_context_evidence([rows[1]],rows,'en')[2]
    assert context_term_bindings(rows[1].text,evidence,{},'en') == {'window':'窗户'}
    assert context_term_bindings('Open the menu.',evidence,{},'en') == {}


def test_canonical_case_normalization_preserves_literal_definition():
    from pipeline.translate.context_evidence import context_term_bindings
    rows = [sub(1,'Here, Window means the glass Window.'),sub(2,'Close this Window.')]
    evidence = build_context_evidence([rows[1]],rows,'en')[2]
    assert evidence['supported'][0]['source_span'] == rows[0].text[:-1]
    assert context_term_bindings(rows[1].text,evidence,{},'en') == {'Window':'窗户'}


def test_local_patch_must_not_copy_retained_clause_twice():
    original = '他姐妹把我兄弟的这个手柄给了他'
    i = {'source_text':'His sister gave my brother this controller.','translated':original}
    d = {'text':'他姐妹把我兄弟的这个手柄给了我兄弟','errors':[
        {'type':'omission','severity':'major','source_span':'gave my brother this controller',
         'translation_span':'把','replacement':'把我兄弟的这个手柄给了我兄弟','translation_start':3}]}
    assert 'introduced_repetition' in validate_review_evidence(i,d,check_model_text=False)
    # Existing intentional repetition is not a newly introduced duplicate.
    d2 = {'text':'我不能开门，等一下。','errors':decision()['errors']}
    assert validate_review_evidence(item(),d2) == []


def test_keep_does_not_resolve_unsupported_korean_gender():
    from pipeline.long_video import _evaluate_round_two_decision
    i = {'source_text':'내 동생도 와요.','translated':'我弟弟也来。',
         'source_language':'ko','reasons':['kinship_gender_unverified']}
    result = _evaluate_round_two_decision(i,{'decision':'keep','confidence':1}, {})
    assert not result['accepted'] and 'kinship_gender_unverified' in result['validation_reasons']


def test_literal_word_patch_cannot_use_right_word_elsewhere_as_evidence():
    from pipeline.long_video import _evaluate_round_two_decision
    source = '여기서 창은 유리창을 뜻해요.'
    evidence = build_context_evidence([sub(1,source)],[sub(1,source)],'ko')[1]
    i = {'source_text':source,'source_language':'ko','translated':'这里的“창”指的是窗户。',
         'reasons':['hangul_residue'],'context_evidence':evidence}
    d = {'decision':'replace','text':'这里的“门”指的是窗户。','confidence':0.99,'errors':[
        {'type':'word_sense','severity':'major','source_span':source,
         'translation_span':'창','replacement':'门'}]}
    result = _evaluate_round_two_decision(i,d,{})
    assert not result['accepted'] and 'literal_patch_mismatch:창' in result['validation_reasons']
    d['text']='这里的“窗”指的是窗户。'
    d['errors'][0]['replacement']='窗'
    assert _evaluate_round_two_decision(i,d,{})['accepted']


def test_missing_explicit_kinship_enters_risk_queue_without_rewriting():
    from pipeline.candidates import SourceCandidate
    from pipeline.risk_queue import build_risk_queue
    source='Her brother arrived before my younger sister.'
    candidate=SourceCandidate(key='1',start='00:00:00,000',end='00:00:04,000',primary_evidence=source)
    risk=build_risk_queue([candidate],[sub(1,'她比我妹妹早到。')])[0]
    assert 'context_resolution_unverified' in risk.reasons
    assert risk.translated=='她比我妹妹早到。'


def test_risk_prompt_and_reviewer_share_canonical_context_ids():
    from pipeline.candidates import SourceCandidate
    from pipeline.risk_queue import build_risk_queue
    from pipeline.long_video import _round_two_prompt, _evaluate_round_two_decision
    source = [sub(7,'Mira is a woman.'),sub(20,'Mira is waiting.')]
    source[1].start = '00:00:06,000'
    source[1].end = '00:00:10,000'
    candidates = [SourceCandidate(key=str(s.id),start=s.start,end=s.end,primary_evidence=s.text) for s in source]
    translated = [sub(7,'她是女性'),Subtitle(20,source[1].start,source[1].end,'')]
    risks = build_risk_queue(candidates, translated)
    risk = next(row for row in risks if row.subtitle_id == 20).to_dict()
    assert risk['context_evidence']['supported'][0]['source_id'] == 7
    assert json.loads(_round_two_prompt([risk],{},'en'))['items'][0]['context_evidence'] == risk['context_evidence']
    outcome = _evaluate_round_two_decision(item(), {**decision(), 'errors':[]}, {})
    assert 'missing_error_evidence' in outcome['validation_reasons']


def item():
    return {'source_text': 'I cannot open the door.', 'translated': '我不愿意开门，等一下。', 'source_language': 'en'}


def decision():
    return {'decision': 'replace', 'text': '我不能开门，等一下。', 'errors': [
        {'type': 'ability_willingness', 'severity': 'major', 'source_span': 'cannot',
         'translation_span': '不愿意', 'replacement': '不能'}]}


def test_patch_preserves_correct_surroundings():
    assert validate_review_evidence(item(), decision()) == []


def test_gate_uses_validated_patch_and_discards_unmapped_style_edit():
    from pipeline.long_video import _evaluate_round_two_decision
    i = {**item(), 'reasons':['negation_missing']}
    d = {**decision(), 'text':'我不能开门，稍等一下吧。','confidence':0.99,'reason':'cannot'}
    outcome = _evaluate_round_two_decision(i,d,{})
    assert outcome['accepted'] and outcome['discarded_unmapped_rewrite']
    assert outcome['text'] == '我不能开门，等一下。'


@pytest.mark.parametrize('change,reason', [
    ({'text': '我不能开门，稍等一下吧。'}, 'nonminimal_rewrite'),
    ({'errors': []}, 'missing_error_evidence'),
    ({'errors': [{'type': 'number', 'severity': 'major', 'source_span': 'other', 'translation_span': '不愿意', 'replacement': '不能'}]}, 'canonical_evidence_invalid'),
])
def test_invalid_localized_proposal(change, reason):
    assert reason in validate_review_evidence(item(), {**decision(), **change})


def test_repeated_span_requires_exact_offset_and_overlap_rejected():
    source = {**item(), 'translated': '不愿意，不愿意'}
    d = {**decision(), 'text': '不能，不愿意'}
    assert 'translation_span_ambiguous' in validate_review_evidence(source, d)
    d['errors'][0]['translation_start'] = 0
    assert validate_review_evidence(source, d) == []
    d['errors'].append(dict(d['errors'][0]))
    assert 'overlapping_patches' in validate_review_evidence(source, d)


def test_empty_translation_exception_and_wrong_type_refused():
    i = {'source_text': 'Wait!', 'translated': ''}
    d = {'text': '等等！', 'errors': [{'type': 'omission', 'severity': 'major', 'source_span': 'Wait!', 'translation_span': '', 'translation_start': 0, 'replacement': '等等！'}]}
    assert validate_review_evidence(i, d) == []
    d['errors'][0]['type'] = 'polish_everything'
    assert 'invalid_error_type' in validate_review_evidence(i, d)


def test_prompt_integration_keeps_canonical_provenance():
    from pipeline.translate.prompt_builder import load_prompt_builder
    rows = [sub(1, 'Mira is a woman.'), sub(2, 'Mira is waiting.')]
    prompt = load_prompt_builder('data', 'en').build([rows[-1]], all_subs=rows)
    assert '【有原文依据的上下文】' in prompt and 'Mira is a woman.' in prompt
    assert 'source_sha256' not in prompt  # Local proof, not model token overhead.
    proof = build_context_evidence([rows[-1]], rows, 'en')[2]
    assert proof['supported'][0]['source_sha256']
    legacy_builder = load_prompt_builder('data', 'en')
    legacy_builder.evidence_layout = 'audit-json-v1'
    assert 'source_sha256' in legacy_builder.build([rows[-1]], all_subs=rows)


def test_reviewer_parser_and_prompt_preserve_errors():
    from pipeline.long_video import _round_two_prompt, _parse_round_two_response
    p = json.loads(_round_two_prompt([{'subtitle_id': 1, **item()}], {}, 'en'))
    assert 'errors' in p['output_schema']['results'][0]
    parsed = _parse_round_two_response(json.dumps({'results': [{'id': 1, 'confidence': 0.99, 'reason': 'cannot 表示不能', **decision()}]}), {1})
    assert parsed[1]['errors'] == decision()['errors']


@pytest.mark.parametrize('language', ['en','ja','ko'])
def test_old_paid_cache_kept_for_human_without_auto_replace(language):
    from pipeline.long_video import _round_two_reusable_results
    active = [{'subtitle_id':1,'key':'stable','source_language':language}]
    manifest = {'options':{'schema':'subtitle-decisions-v6','source_language':language},
                'entries':[{'id':1,'key':'stable'}], 'batches':{'0':{'results':[
                    {'id':1,'decision':'replace','translated':'旧付费候选','confidence':1,'reason':'旧协议'}]}}}
    reused = _round_two_reusable_results(manifest, active)
    assert reused[1]['text'] == '旧付费候选'
    assert reused[1]['decision'] == 'review'


def test_new_teaching_frozen_inputs_and_current_prompt_hashes():
    import hashlib
    from pathlib import Path
    from pipeline.translation_quality import load_quality_pack, verify_quality_manifest, normalized_quality_source
    root = Path(__file__).resolve().parents[1]
    fixture = root/'tests/fixtures/translation_quality_v3'
    verify_quality_manifest(fixture/'manifest.json')
    regression = load_quality_pack(fixture/'regression.json')
    assert len(regression) == 32
    held = load_quality_pack(fixture/'holdout.json')
    assert all(sum(row['language'] == lang for row in held) == 20 for lang in ('en','ja','ko'))
    teaching = json.loads((fixture/'teaching_manifest.json').read_text(encoding='utf-8'))
    for lang in ('en','ja','ko'):
        prompt = root/f'data/prompts/{lang}-zh-CN.txt'
        historical = fixture/f'prompts/{lang}-zh-CN.txt'
        assert hashlib.sha256(historical.read_bytes()).hexdigest() == teaching['prompt_sha256'][lang]
        assert {row['category'] for row in teaching['examples'] if row['language'] == lang} == {'attempt_result','ability_willingness','mood','ownership','kinship'}
        prompt_key = normalized_quality_source(prompt.read_text(encoding='utf-8'))
        assert all(normalized_quality_source(row['source']) not in prompt_key for row in held if row['language'] == lang)


def test_success_checkpoint_retains_paid_error_evidence(tmp_path, monkeypatch):
    from pipeline import long_video
    monkeypatch.setattr(long_video,'_load_glossary',lambda *a,**k:{})
    monkeypatch.setattr(long_video,'thinking_policy_report',lambda translator:{'mode':'on'})
    row = {**item(), 'subtitle_id':1, 'key':'stable','reasons':['negation_missing']}
    d = {**decision(), 'id':1,'confidence':0.99,'reason':'cannot'}
    class Fake:
        def _call_api(self, prompt):
            return json.dumps({'results':[d]}),10,10
    source = tmp_path/'risk.json'
    source.write_text('{}',encoding='utf-8')
    manifest = tmp_path/'review.manifest.json'
    args = dict(items=[row],model='test',api_key='unused',game='wuwa',translator=Fake(),
                input_path=str(source),manifest_path=str(manifest),source_language='en')
    first = long_video._round_two_serial(**args)
    assert first[1]['errors'] == d['errors']
    assert json.loads(manifest.read_text(encoding='utf-8'))['batches']['0']['results'][0]['errors'] == d['errors']
    class NoCall:
        def _call_api(self,prompt):
            raise AssertionError('Paid result should resume without another call')
    second = long_video._round_two_serial(**{**args,'translator':NoCall(),'resume':True})
    assert second[1]['errors'] == d['errors']
    assert long_video._evaluate_round_two_decision(row,second[1],{})['accepted']


def test_delivery_failure_keeps_review_evidence(tmp_path, monkeypatch):
    from pathlib import Path
    import pipeline.main as main_pipeline
    from pipeline import long_video
    from pipeline.parser.srt_parser import save_srt
    source = tmp_path/'source.srt'
    target = tmp_path/'target.zh.srt'
    save_srt(str(source),[sub(1,'She is not here.')])
    def fake_pipeline(input_path, output_path, **kwargs):
        # The paid checkpoint is already present. A resume must not request or
        # rewrite this translation merely to exercise final publication.
        assert Path(output_path).read_bytes() == frozen_translation
        return 0
    d = {'id':1,'decision':'replace','text':'她不在这里','confidence':0.99,'reason':'not here',
         'errors':[{'type':'negation','severity':'major','source_span':'not here','translation_span':'在','replacement':'不在'}]}
    monkeypatch.setattr(main_pipeline,'run_pipeline',fake_pipeline)
    def no_call(*args, **kwargs):
        pytest.fail('General negation suggestions must not trigger another automatic model pass')
    monkeypatch.setattr(long_video,'_round_two',no_call)
    from pipeline.risk_queue_store import save_round2_results
    from pipeline.parser.srt_parser import subtitle_key
    paths = long_video._stage_paths(str(target))
    data_dir = str(Path(__file__).resolve().parents[1]/'data')
    # Model a coherent paid task, not an orphan diagnostic with an unknown
    # request history. The separate source-freeze regressions require those
    # orphan cases to stop before any preparation or provider call.
    long_video._write_union(str(source), str(source), paths['union'],
                            display_map_path=paths['display_map'], data_dir=data_dir)
    long_video._prepare_en_translation_input(paths['union'], paths['translation_input'],
                                             data_dir=data_dir)
    save_srt(paths['round1_translation'], [sub(1,'她在这里')])
    frozen_translation = Path(paths['round1_translation']).read_bytes()
    from pipeline.pipeline_manifest import create_manifest, set_batch, save_manifest, file_sha256
    paid = create_manifest(paths['translation_input'], {}, [])
    set_batch(paid, '0', 'success', results=[{
        'id': 1, 'original': 'She is not here.', 'translated': '她在这里'}])
    save_manifest(paths['round1_manifest'], paid)
    frozen = {name: Path(paths[name]).read_bytes()
              for name in ('union', 'translation_input', 'round1_manifest', 'round1_translation')}
    assert paid['input']['sha256'] == file_sha256(paths['translation_input'])
    # An already paid diagnostic remains available even when final publishing
    # fails. Its historical accepted flag is not current application authority.
    save_round2_results(paths['round2_results'], [{
        'key': subtitle_key(sub(1, 'She is not here.')), 'errors': d['errors'],
        'round2_text': d['text'], 'accepted': True, 'state': 'resolved'}])
    def failed_publish(*args,**kwargs):
        raise RuntimeError('synthetic publisher failed')
    monkeypatch.setattr(long_video,'_publish_final',failed_publish)
    with pytest.raises(RuntimeError,match='synthetic publisher failed'):
        long_video.run_long_video(str(source),str(source),str(target),'test','unused',8,'wuwa',True,
                                  data_dir=data_dir)
    assert all(Path(paths[name]).read_bytes() == value for name,value in frozen.items())
    paths = long_video._stage_paths(str(target))
    stored = json.loads(Path(paths['round2_results']).read_text(encoding='utf-8'))
    assert stored['items'][0]['errors'] == d['errors']
    assert stored['items'][0]['accepted'] is False
    assert stored['items'][0]['applied'] == 'round1'

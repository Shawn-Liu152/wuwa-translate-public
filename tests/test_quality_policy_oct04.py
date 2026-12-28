"""Exercise the paid-output failure seam without calling a provider."""
import hashlib
import json
from pathlib import Path

import pytest

from pipeline import long_video
from pipeline.parser.srt_parser import Subtitle
from pipeline.task_evidence import validate_pack
from pipeline.translate.prompt_builder import PromptBuilder


def cue(i, text):
    return Subtitle(i, f'00:00:{i:02d},000', f'00:00:{i+1:02d},000', text)


def evidence_pack(rows):
    return validate_pack({'schema_version': 1, 'language': 'en',
        'source_patches': [], 'terms': [
            {'source': 'Sin', 'target': target, 'source_quote': row.text,
             'evidence_quote': proof, 'evidence_uri': 'task-local:scene.txt',
             'confirmed': True}
            for row, target, proof in zip(rows, ['心', '罪'], ['Hsin / 心', 'Sin means wrongdoing / 罪'])
        ]}, rows, 'en')


def test_task_terms_can_have_different_senses_in_same_batch():
    rows = [cue(1, 'Sin is waiting here.'), cue(2, 'Sin means wrongdoing.')]
    builder = PromptBuilder(str(Path(__file__).parents[1] / 'data/prompt_template.txt'))
    prompt = builder.build(rows, glossary={}, all_subs=rows,
                           global_context={'task_evidence': evidence_pack(rows)})
    assert '【逐条任务证据】' in prompt
    assert '[1] Sin = 心' in prompt and '[2] Sin = 罪' in prompt
    assert '仅适用于列出的 ID' in prompt


@pytest.mark.parametrize('source,r1,r2,wrong,replacement', [
    ('Lady Sheen calls it modular management,', '心大人称之为模块化管理，', '那位夫人称之为模块化管理，', '心大人', '那位夫人'),
    ('Ministry of Sentinel Affairs.', '岁主事务司还知之甚少。', '岁主事务司。', '岁主事务司还知之甚少。', '岁主事务司。'),
    ('Top Tier.', '太顶了。', '最高声骸品级。', '太顶了。', '最高声骸品级。'),
    ('Focus on sushi.', '专注目标。', '专注寿司。', '专注目标', '专注寿司'),
])
def test_self_confident_semantic_rewrite_is_only_a_suggestion(source, r1, r2, wrong, replacement):
    item = {'subtitle_id': 1, 'start': '00:00:00,000', 'end': '00:00:08,000',
            'source_text': source, 'english': source, 'translated': r1,
            'source_language': 'en', 'reasons': ['unknown_entity:Sheen', 'incomplete_fragment']}
    decision = {'decision': 'replace', 'text': r2, 'confidence': .99,
        'errors': [{'type': 'entity', 'severity': 'major', 'source_span': source,
                    'translation_span': wrong, 'replacement': replacement}]}
    result = long_video._evaluate_evidence_review_decision(item, decision, {})
    assert result['text'] == r1 and result['applied'] == 'round1'
    assert not result['accepted']
    assert result['suggestion_text'] == r2
    assert 'independent_patch_proof_missing' in result['validation_reasons']


def test_minimal_digit_fix_keeps_the_entire_sentence_and_has_a_receipt():
    item = {'subtitle_id': 1, 'start': '00:00:00,000', 'end': '00:00:08,000',
            'source_text': 'I did 20 pulls.', 'english': 'I did 20 pulls.',
            'translated': '我抽了10次。', 'source_language': 'en', 'reasons': ['number_mismatch']}
    decision = {'decision': 'replace', 'text': '我抽了20次。', 'confidence': .99,
        'errors': [{'type': 'number', 'severity': 'major', 'source_span': '20',
                    'translation_span': '10', 'replacement': '20'}]}
    result = long_video._evaluate_evidence_review_decision(item, decision, {})
    assert result['text'] == '我抽了20次。' and result['accepted']
    assert result['patch_proofs'][0]['kind'] == 'single_numeric_token'
    decision['errors'][0]['replacement'] = '20次成功抽到'
    decision['text'] = '我抽了20次成功抽到次。'
    assert not long_video._evaluate_evidence_review_decision(item, decision, {})['accepted']


def test_unresolved_source_does_not_enter_another_translation_request():
    assert long_video._review_application_route({'reasons': ['source_unresolved', 'number_mismatch']}) == 'source_evidence_needed'
    assert long_video._review_application_route({'reasons': ['unknown_entity:Swarming']}) == 'diagnostic_only'


def test_reviewer_sees_both_neighbor_source_and_chinese_but_cannot_move_text():
    item = {'subtitle_id': 2, 'source_text': 'me.', 'english': 'me.', 'translated': '心里。',
            'neighbor_before': {'id': 1, 'source_text': 'It struck a chord with', 'round1_chinese': '这戳到了我'},
            'neighbor_after': {'id': 3, 'source_text': 'Next.', 'round1_chinese': '接下来。'}}
    payload = json.loads(long_video._round_two_prompt([item], {}, 'en'))
    assert payload['items'][0]['neighbor_before']['round1_chinese'] == '这戳到了我'
    assert '跨 ID' in ' '.join(payload['rules'])


def test_task_scoped_literal_term_has_positive_fix_and_stale_binding_refuses_it():
    from pipeline.task_evidence import term_evidence_for_cues
    from pipeline.translate.review_policy import deterministic_decision
    row = cue(1, 'Sin is waiting here.')
    pack = evidence_pack([row])
    item = {'subtitle_id': row.id, 'start': row.start, 'end': row.end,
            'source_text': row.text, 'translated': 'Sin在等。', 'source_language': 'en',
            'reasons': ['term_mismatch'], 'term_hints': {'Sin': '心'},
            'task_term_evidence': term_evidence_for_cues(pack, [row], 'en')[row.id]}
    decision = deterministic_decision(item)
    result = long_video._evaluate_evidence_review_decision(item, decision, {})
    assert result['text'] == '心在等。' and result['accepted']
    assert result['patch_proofs'][0]['kind'] == 'task_attested_literal_term'
    item['source_text'] = 'Sin means wrongdoing.'
    assert long_video._review_application_route(item) == 'diagnostic_only'
    assert not long_video._evaluate_evidence_review_decision(item, decision, {})['accepted']


def test_on_demand_term_patch_cannot_replace_a_name_substring():
    from pipeline.task_evidence import term_evidence_for_cues
    from pipeline.translate.review_policy import patch_proofs
    row = cue(1, 'Sin is waiting here.')
    item = {'subtitle_id': row.id, 'start': row.start, 'end': row.end,
            'source_text': row.text, 'translated': 'Sinister在等。',
            'reasons': ['term_mismatch'],
            'task_term_evidence': term_evidence_for_cues(evidence_pack([row]), [row], 'en')[row.id]}
    decision = {'errors': [{'type': 'terminology', 'source_span': 'Sin',
                            'translation_span': 'Sin', 'replacement': '心'}]}
    assert patch_proofs(item, decision)[1] == ['independent_patch_proof_missing']


def test_aggregated_unit_preserves_any_audio_evidence_requirement():
    item = {'subtitle_id': 1, 'source_text': 'Wait 20 seconds.',
            'translated': '等10秒。', 'reasons': ['number_mismatch']}
    merged = long_video._aggregate_round_two_items([item, {**item, 'needs_audio_evidence': True}])[0]
    assert long_video._review_application_route(merged) == 'source_evidence_needed'


@pytest.mark.parametrize('language,source,old,new', [
    ('en', 'Wait 20 seconds.', '等10秒。', '等20秒。'),
    ('ja', '20秒待って。', '等10秒。', '等20秒。'),
    ('ko', '20초 기다려요.', '等10秒。', '等20秒。'),
])
def test_local_proven_corrections_do_not_require_a_model(language, source, old, new):
    from pipeline.translate.review_policy import deterministic_decision
    item = {'subtitle_id': 1, 'start': '00:00:00,000', 'end': '00:00:08,000',
            'source_text': source, 'english': source, 'translated': old,
            'source_language': language, 'reasons': ['number_mismatch']}
    decision = deterministic_decision(item)
    assert decision['origin'] == 'deterministic_evidence'
    outcome = long_video._evaluate_evidence_review_decision(item, decision, {})
    assert outcome['accepted'] and outcome['text'] == new


@pytest.mark.parametrize('source,old', [
    ('Version v20.', '版本v10。'), ('20.5 seconds.', '10.5秒。'),
    ('Wait 20 seconds, then 30 seconds.', '等10秒，再等30秒。'),
    ('-20 degrees.', '10度。'), ('20/30 done.', '10/30完成。'),
])
def test_ambiguous_numeric_roles_and_formats_do_not_get_blind_substitutions(source, old):
    from pipeline.translate.review_policy import deterministic_decision
    item = {'subtitle_id': 1, 'source_text': source, 'translated': old, 'reasons': ['number_mismatch']}
    assert deterministic_decision(item) is None


def test_round1_prompt_and_retry_validation_share_per_id_task_evidence(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from pipeline import main
    from pipeline.parser.srt_parser import parse_srt, save_srt
    from pipeline.translate.llm import TranslateResult
    rows = [cue(1, 'Sin is waiting here.'), cue(2, 'Sin means wrongdoing.')]
    pack = evidence_pack(rows)
    glossary = SimpleNamespace(extract_from_text=lambda *a, **kw: {'Sin': '罪'}, list_all=lambda **kw: [])
    monkeypatch.setattr(main, 'load_glossary_db', lambda *a, **kw: glossary)
    builder = PromptBuilder(str(Path(__file__).parents[1] / 'data/prompt_template.txt'))
    monkeypatch.setattr(main, 'load_prompt_builder', lambda *a, **kw: builder)
    import pipeline.translation_memory as memory
    monkeypatch.setattr(memory, 'TranslationMemoryStore', lambda *a: SimpleNamespace(list_all=lambda: []))
    for name in ('ENABLE_ALIAS', 'ENABLE_JAPANESE_FILTER', 'ENABLE_MUSIC_DETECTION', 'ENABLE_VALIDATION', 'ENABLE_PROFILER'):
        monkeypatch.setattr(main.Config, name, False)
    calls = []
    class Fake:
        def translate(self, batch, **kwargs):
            calls.append([row.id for row in batch])
            prompt = kwargs['prompt_builder'].build(batch, glossary=kwargs['glossary'],
                all_subs=kwargs['all_subs'], global_context=kwargs['global_context'])
            assert '[1] Sin = 心' in prompt
            if len(calls) == 1:
                assert '[2] Sin = 罪' in prompt
            return [TranslateResult(row.id, row.text,
                ('罪在等' if len(calls) == 1 else '心在等') if row.id == 1 else '罪是恶行') for row in batch]
    monkeypatch.setattr(main, 'create_translator', lambda **kw: Fake())
    source, output = tmp_path / 'source.srt', tmp_path / 'output.srt'
    save_srt(str(source), rows)
    assert main.run_pipeline(str(source), str(output), model='test', api_key='unused',
        batch_size=8, dedupe=False, term_anchor=False, video_context={'task_evidence': pack}) == 0
    assert calls == [[1, 2], [1]]
    assert [row.text for row in parse_srt(str(output))] == ['心在等', '罪是恶行']


def test_actual_long_video_auto_stage_retains_semantic_risk_without_model_call(tmp_path, monkeypatch):
    from pipeline import main
    from pipeline.parser.srt_parser import parse_srt, save_srt
    source, output = tmp_path / 'source.srt', tmp_path / 'final.zh.srt'
    save_srt(str(source), [cue(1, 'She is not here.')])
    def fake_round1(input_path, output_path, **kwargs):
        rows = parse_srt(input_path)
        save_srt(output_path, [Subtitle(row.id, row.start, row.end, '她在这里') for row in rows])
        return 0
    def no_round2(*args, **kwargs):
        pytest.fail('The automatic semantic pass must not dispatch a model request')
    monkeypatch.setattr(main, 'run_pipeline', fake_round1)
    monkeypatch.setattr(long_video, '_round_two', no_round2)
    assert long_video.run_long_video(str(source), str(source), str(output),
        'test', 'unused', 8, 'wuwa', False, data_dir=str(Path(__file__).parents[1] / 'data')) == 0
    paths = long_video._stage_paths(str(output))
    stored = json.loads(Path(paths['round2_results']).read_text(encoding='utf-8'))
    assert stored['metrics']['round2_summary']['new_automatic_model_calls'] == 0
    assert any(row['review_route'] == 'diagnostic_only' for row in stored['items'])
    assert all(not row['accepted'] for row in stored['items'])
    assert '她在这里' in Path(paths['round2']).read_text(encoding='utf-8-sig')


def test_actual_long_video_number_fix_is_local_and_recorded(tmp_path, monkeypatch):
    from pipeline import main
    from pipeline.parser.srt_parser import parse_srt, save_srt
    source, output = tmp_path / 'source.srt', tmp_path / 'final.zh.srt'
    save_srt(str(source), [Subtitle(1, '00:00:00,000', '00:00:06,000', 'Wait 20 seconds.')])
    def fake_round1(input_path, output_path, **kwargs):
        row = parse_srt(input_path)[0]
        save_srt(output_path, [Subtitle(row.id, row.start, row.end, '等10秒')])
        return 0
    monkeypatch.setattr(main, 'run_pipeline', fake_round1)
    monkeypatch.setattr(long_video, '_round_two', lambda *a, **k: pytest.fail('No provider for local numeric fix'))
    assert long_video.run_long_video(str(source), str(source), str(output),
        'test', 'unused', 8, 'wuwa', False, data_dir=str(Path(__file__).parents[1] / 'data')) == 0
    paths = long_video._stage_paths(str(output))
    assert parse_srt(paths['round2'])[0].text == '等20秒'
    results = json.loads(Path(paths['round2_results']).read_text(encoding='utf-8'))
    assert results['metrics']['round2_summary']['deterministic_patch_units'] == 1
    assert results['items'][0]['patch_proofs'][0]['kind'] == 'single_numeric_token'
    metrics = json.loads(Path(paths['metrics']).read_text(encoding='utf-8'))
    assert metrics['round2']['round2_summary']['new_automatic_model_calls'] == 0

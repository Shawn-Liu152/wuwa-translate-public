"""Synthetic source evidence and paid resume freeze regressions; no model calls."""
import json
from pathlib import Path

import pytest

from pipeline import long_video
from pipeline.pipeline_manifest import file_sha256
from pipeline.preprocess.en_entity_normalize import normalize_en_entities


@pytest.mark.parametrize('source', ['main one', 'main-one', 'Main One', "Jingram's skill"])
def test_edit_distance_cannot_create_source_entity(source, tmp_path):
    result = normalize_en_entities(source, glossary={'Minion': '小兵', 'Jingran': '景燃'},
                                   data_dir=str(tmp_path))
    assert result.text == source
    assert result.canonical == ()
    assert result.candidates
    assert result.events
    assert all(event.decision == 'rejected' for event in result.events)
    assert all(event.before_sha256 == event.after_sha256 for event in result.events)


def test_exact_split_alias_case_and_possessive_have_source_evidence(tmp_path):
    (tmp_path / 'asr_corrections_en.json').write_text(
        json.dumps({'jin Gran': 'Jingran'}), encoding='utf-8')
    result = normalize_en_entities("jin Gran's skill meets jingran and Qing Xiao.",
        glossary={'Jingran': '景燃', 'Qingxiao': '清宵'}, data_dir=str(tmp_path))
    assert result.text == "Jingran's skill meets Jingran and Qingxiao."
    assert result.canonical == ('Jingran', 'Qingxiao')


def _fixture(tmp_path, monkeypatch, *, paid=True):
    primary, secondary = tmp_path / 'primary.srt', tmp_path / 'secondary.srt'
    primary.write_text('1\n00:00:00,000 --> 00:00:02,000\nmain one\n', encoding='utf-8')
    secondary.write_text('', encoding='utf-8')
    output = str(tmp_path / 'final.zh.srt')
    paths = long_video._stage_paths(output)
    for key in ('union', 'translation_input'):
        Path(paths[key]).write_bytes(primary.read_bytes())
    Path(paths['display_map']).write_text('{}', encoding='utf-8')
    audit = paths['union'] + '.source-changes.json'
    Path(audit).write_text('{}', encoding='utf-8')
    outputs = [paths['union'], audit, paths['display_map']]
    cache = {'version': 1, 'fingerprint': 'same',
             'outputs': {path: file_sha256(path) for path in outputs},
             'candidates': [], 'primary_count': 1, 'secondary_count': 0}
    Path(paths['union'] + '.prepare-cache.json').write_text(json.dumps(cache), encoding='utf-8')
    manifest = {'schema_version': 1, 'options': {},
                'input': {'path': paths['translation_input'],
                          'sha256': file_sha256(paths['translation_input'])},
                'batches': {'0': {'state': 'success' if paid else 'pending',
                                 'results': [{'id': 1, 'original': 'main one', 'translated': '主要的那个'}]
                                            if paid else []}}}
    Path(paths['round1_manifest']).write_text(json.dumps(manifest), encoding='utf-8')
    monkeypatch.setattr(long_video, '_union_cache_fingerprint', lambda *a, **k: 'same')
    return primary, secondary, output, paths


@pytest.mark.parametrize('damage', ['fingerprint', 'missing_cache', 'union', 'audit',
                                    'display_map', 'translation_input', 'missing_input'])
def test_paid_resume_stops_before_preparation_and_preserves_files(tmp_path, monkeypatch, damage):
    primary, secondary, output, paths = _fixture(tmp_path, monkeypatch)
    cache_path = Path(paths['union'] + '.prepare-cache.json')
    if damage == 'fingerprint':
        monkeypatch.setattr(long_video, '_union_cache_fingerprint', lambda *a, **k: 'upgraded')
    elif damage == 'missing_cache':
        cache_path.unlink()
    elif damage == 'missing_input':
        Path(paths['translation_input']).unlink()
    else:
        path = paths['union'] + '.source-changes.json' if damage == 'audit' else paths[damage]
        Path(path).write_text('changed', encoding='utf-8')
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    from pipeline import media_timeline
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda _: None)
    def forbidden(*a, **k):
        raise AssertionError('source preparation must not run for damaged paid resume')
    monkeypatch.setattr(long_video, '_write_union', forbidden)
    with pytest.raises(ValueError, match='原快照|source.*frozen|源.*冻结'):
        long_video.run_long_video(str(primary), str(secondary), output,
            model='synthetic', api_key='synthetic', batch_size=1, game='synthetic', resume=True)
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


@pytest.mark.parametrize('paid', [True, False])
def test_intact_paid_or_unpaid_preparation_can_continue(tmp_path, monkeypatch, paid):
    primary, secondary, _, paths = _fixture(tmp_path, monkeypatch, paid=paid)
    if not paid:
        Path(paths['union'] + '.prepare-cache.json').unlink()
    long_video._validate_paid_source_resume(paths, str(primary), str(secondary), 'en')


def test_intact_paid_run_reuses_frozen_input_bytes(tmp_path, monkeypatch):
    from pipeline import main, media_timeline
    primary, secondary, output, paths = _fixture(tmp_path, monkeypatch)
    # Preserve a valid alternative SRT serialization, proving it was not saved again.
    input_path = Path(paths['translation_input'])
    input_path.write_bytes(input_path.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n'))
    manifest_path = Path(paths['round1_manifest'])
    document = json.loads(manifest_path.read_text(encoding='utf-8'))
    document['input']['sha256'] = file_sha256(str(input_path))
    manifest_path.write_text(json.dumps(document), encoding='utf-8')
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda _: None)
    reached = []
    def stop_at_round_one(source, *args, **kwargs):
        reached.append(source)
        assert Path(source).read_bytes() == before[input_path]
        return 1
    monkeypatch.setattr(main, 'run_pipeline', stop_at_round_one)
    assert long_video.run_long_video(str(primary), str(secondary), output,
        model='synthetic', api_key='synthetic', batch_size=1, game='synthetic', resume=True) == 1
    assert reached == [str(input_path)]
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


def test_paid_task_patch_cannot_rewrite_source_or_audit_before_freeze_guard(tmp_path, monkeypatch):
    from pipeline import media_timeline, task_evidence
    primary, secondary, output, paths = _fixture(tmp_path, monkeypatch)
    task_source = Path(output).with_suffix('.task-source.srt')
    task_source.write_text('frozen task source', encoding='utf-8')
    Path(str(task_source) + '.audit.json').write_text('{"frozen":true}', encoding='utf-8')
    Path(paths['union'] + '.prepare-cache.json').unlink()
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda _: None)
    monkeypatch.setattr(task_evidence, 'validate_pack', lambda pack, *a: pack)
    monkeypatch.setattr(task_evidence, 'apply_source_patches', lambda rows, _: (rows, [{'synthetic': True}]))
    monkeypatch.setattr(task_evidence, 'pack_sha256', lambda _: 'synthetic-task-pack')
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(ValueError, match='原快照|源.*冻结'):
        long_video.run_long_video(str(primary), str(secondary), output,
            model='synthetic', api_key='synthetic', batch_size=1, game='synthetic', resume=True,
            video_context={'task_evidence': {'synthetic': True}})
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


@pytest.mark.parametrize('damage', ['missing_cache', 'changed_fingerprint', 'changed_union'])
def test_paid_cache_changes_after_guard_cannot_fall_back_to_rebuilding(tmp_path, monkeypatch, damage):
    from pipeline import media_timeline
    primary, secondary, output, paths = _fixture(tmp_path, monkeypatch)
    actual_guard = long_video._validate_paid_source_resume
    after_race = {}
    def guarded_then_changed(*args, **kwargs):
        result = actual_guard(*args, **kwargs)
        if damage == 'missing_cache':
            Path(paths['union'] + '.prepare-cache.json').unlink()
        elif damage == 'changed_fingerprint':
            monkeypatch.setattr(long_video, '_union_cache_fingerprint', lambda *a, **k: 'changed-after-guard')
        else:
            Path(paths['union']).write_text('changed-after-guard', encoding='utf-8')
        after_race.update({p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()})
        return result
    monkeypatch.setattr(long_video, '_validate_paid_source_resume', guarded_then_changed)
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda _: None)
    with pytest.raises(ValueError, match='原快照|源.*冻结'):
        long_video.run_long_video(str(primary), str(secondary), output,
            model='synthetic', api_key='synthetic', batch_size=1, game='synthetic', resume=True)
    assert after_race == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


@pytest.mark.parametrize('marker', ['request_observations', 'attempts', 'response_attempts', 'logical_calls'])
def test_failed_request_without_results_is_still_protected(tmp_path, monkeypatch, marker):
    primary, secondary, _, paths = _fixture(tmp_path, monkeypatch, paid=False)
    manifest_path = Path(paths['round1_manifest'])
    document = json.loads(manifest_path.read_text(encoding='utf-8'))
    batch = document['batches']['0']
    batch['state'] = 'failed'
    if marker == 'attempts':
        batch['attempts'] = 1
    else:
        batch['metrics'] = ({'request_observations': [{}]} if marker == 'request_observations'
                            else {'request_stats': {'logical_calls': 1}} if marker == 'logical_calls'
                            else {'response_attempts': 1})
    manifest_path.write_text(json.dumps(document), encoding='utf-8')
    Path(paths['union'] + '.prepare-cache.json').unlink()
    with pytest.raises(ValueError):
        long_video._validate_paid_source_resume(paths, str(primary), str(secondary), 'en')


@pytest.mark.parametrize('damage', ['missing', 'empty_object', 'missing_batches', 'unknown_batch_state'])
@pytest.mark.parametrize('artifact', ['round1_translation', 'round1'])
def test_unknown_manifest_with_orphan_translation_cannot_restart_paid_source(tmp_path, monkeypatch, damage, artifact):
    primary, secondary, output, paths = _fixture(tmp_path, monkeypatch)
    manifest_path = Path(paths['round1_manifest'])
    document = json.loads(manifest_path.read_text(encoding='utf-8'))
    if damage == 'missing':
        manifest_path.unlink()
    else:
        if damage == 'empty_object':
            document = {}
        elif damage == 'missing_batches':
            document.pop('batches')
        else:
            document['batches'] = {'0': {'state': 'unrecognized'}}
        manifest_path.write_text(json.dumps(document), encoding='utf-8')
    Path(paths[artifact]).write_text('1\n00:00:00,000 --> 00:00:02,000\n旧自动译文\n', encoding='utf-8')
    Path(paths['union'] + '.prepare-cache.json').unlink()
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    from pipeline import media_timeline
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda _: None)
    monkeypatch.setattr(long_video, '_write_union', lambda *a, **k: pytest.fail('orphan paid source reached preparation'))
    with pytest.raises(ValueError, match='原快照|源.*冻结'):
        long_video.run_long_video(str(primary), str(secondary), output,
            model='synthetic', api_key='synthetic', batch_size=1, game='synthetic', resume=True)
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


@pytest.mark.parametrize('language', ['ja', 'ko'])
def test_reconstruction_request_before_round_one_manifest_is_frozen(tmp_path, monkeypatch, language):
    primary, secondary, output, _ = _fixture(tmp_path, monkeypatch)
    paths = long_video._stage_paths(output, language)
    Path(paths['round1_manifest']).unlink()
    # Actual reconstruction trace schema: calls are recorded independently of resolution.
    Path(paths['reconstruction_trace']).write_text(json.dumps({
        'summary': {'source_language': language, 'called': 1, 'error': 1},
        'entries': [{'reconstruction_called': True, 'reconstruction_status': 'called_error', 'applied': False}],
    }), encoding='utf-8')
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(ValueError, match='原快照|源.*冻结'):
        long_video._validate_paid_source_resume(paths, str(primary), str(secondary), language)
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


def test_round_two_part_manifest_requests_without_combined_manifest_are_frozen(tmp_path, monkeypatch):
    primary, secondary, _, paths = _fixture(tmp_path, monkeypatch, paid=False)
    Path(paths['round1_manifest']).unlink()
    partial = Path(paths['round2_manifest'] + '.part-0000')
    partial.write_text(json.dumps({'schema_version': 1, 'options': {},
        'input': {'sha256': 'synthetic'},
        'batches': {'0': {'state': 'failed', 'metrics': {'request_observations': [{}]}}}}), encoding='utf-8')
    Path(paths['union'] + '.prepare-cache.json').unlink()
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(ValueError, match='原快照|源.*冻结'):
        long_video._validate_paid_source_resume(paths, str(primary), str(secondary), 'en')
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


def test_source_preparation_without_manifest_or_paid_outputs_can_rebuild(tmp_path, monkeypatch):
    primary, secondary, _, paths = _fixture(tmp_path, monkeypatch, paid=False)
    Path(paths['round1_manifest']).unlink()
    Path(paths['union'] + '.prepare-cache.json').unlink()
    assert long_video._validate_paid_source_resume(paths, str(primary), str(secondary), 'en') is False


def test_orphan_round_two_decisions_cannot_restart_paid_source(tmp_path, monkeypatch):
    primary, secondary, _, paths = _fixture(tmp_path, monkeypatch, paid=False)
    Path(paths['round1_manifest']).unlink()
    # Real artifact path from _stage_paths; decisions can outlive their manifest.
    Path(paths['round2_results']).write_text(json.dumps({'schema_version': 1, 'results': []}), encoding='utf-8')
    Path(paths['union'] + '.prepare-cache.json').unlink()
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(ValueError, match='原快照|源.*冻结'):
        long_video._validate_paid_source_resume(paths, str(primary), str(secondary), 'en')
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}


@pytest.mark.parametrize('counter', ['attempts', 'response_attempts', 'logical_calls'])
@pytest.mark.parametrize('value', ['1', -1, None, True, {}, []])
def test_invalid_request_counter_cannot_be_treated_as_unpaid(tmp_path, monkeypatch, counter, value):
    primary, secondary, _, paths = _fixture(tmp_path, monkeypatch, paid=False)
    manifest_path = Path(paths['round1_manifest'])
    document = json.loads(manifest_path.read_text(encoding='utf-8'))
    batch = document['batches']['0']
    if counter == 'attempts':
        batch[counter] = value
    elif counter == 'logical_calls':
        batch['metrics'] = {'request_stats': {counter: value}}
    else:
        batch['metrics'] = {counter: value}
    manifest_path.write_text(json.dumps(document), encoding='utf-8')
    Path(paths['union'] + '.prepare-cache.json').unlink()
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises(ValueError, match='原快照|源.*冻结'):
        long_video._validate_paid_source_resume(paths, str(primary), str(secondary), 'en')
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}

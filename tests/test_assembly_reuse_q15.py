"""Packaging changes must not rebuild an identical reviewed full video."""
from pathlib import Path
import json
import pytest

from tests.test_segment_delivery_oct09 import setup, run_final
from web import segment_delivery as delivery


def track_joins(monkeypatch):
    joins = []
    actual = delivery.concat_segments
    def join(*args, **kwargs):
        joins.append(args[1])
        return actual(*args, **kwargs)
    monkeypatch.setattr(delivery, 'concat_segments', join)
    return joins


def test_only_part_limit_change_reuses_identical_full_video(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    joins = track_joins(monkeypatch)
    first = run_final(manager, video, subtitle)
    original = first['artifacts']['final.zh.burned.mp4']
    old_part = first['artifacts']['final.part01.mp4']
    old_binding = first['exports']['burned_video']['input_fingerprint']
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    assert not manager.get('segment-case')['burned_video_current']
    with pytest.raises(FileNotFoundError):
        manager.artifact_path('segment-case', 'final.part01.mp4')
    second = run_final(manager, video, subtitle)
    assert second['burned_video_current'] and second['video_parts_current']
    assert len(joins) == 1
    assert len(encodes) == 2
    assert second['artifacts']['final.zh.burned.mp4'] == original
    assert second['exports']['burned_video']['input_fingerprint'] != old_binding
    assert second['exports']['video_parts']['max_bytes'] == 8_000_000_000
    assert second['artifacts']['final.part01.mp4'] != old_part
    assert Path(old_part).is_file()


def test_legacy_float_16_limit_receipt_is_reused(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    joins = track_joins(monkeypatch)
    first = run_final(manager, video, subtitle)
    record = next((workspace/'segment-delivery').glob('assembly-*.json'))
    value = json.loads(record.read_text(encoding='utf-8'))
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 16.0
    legacy_binding = manager._burn_job_fingerprint(job, video, subtitle)
    legacy = record.with_name(f'assembly-{legacy_binding[:20]}.json')
    assert record != legacy
    record.rename(legacy)
    value['input_fingerprint'] = legacy_binding
    legacy.write_text(json.dumps(value), encoding='utf-8')
    original = legacy.read_bytes()
    job['options']['max_part_gb'] = 8
    manager._save(job)
    second = run_final(manager, video, subtitle)
    assert second['video_parts_current']
    assert len(joins) == 1 and len(encodes) == 2
    assert second['artifacts']['final.zh.burned.mp4'] == first['artifacts']['final.zh.burned.mp4']
    assert legacy.read_bytes() == original


def test_new_nondefault_limit_stays_reusable_across_later_limits(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    joins = track_joins(monkeypatch)
    output = None
    for limit in (8, 4, 16.0, 1.5):
        job = manager._load('segment-case')
        job['options']['max_part_gb'] = limit
        manager._save(job)
        result = run_final(manager, video, subtitle)
        assert result['video_parts_current']
        assert result['exports']['video_parts']['max_bytes'] == round(limit*1_000_000_000)
        assert type(manager._load('segment-case')['options']['max_part_gb']) is type(limit)
        if output is None:
            output = result['artifacts']['final.zh.burned.mp4']
        assert result['artifacts']['final.zh.burned.mp4'] == output
    assert len(joins) == 1 and len(encodes) == 2


def test_verified_legacy_current_limit_can_seed_later_reuse(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    joins = track_joins(monkeypatch)
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    first = run_final(manager, video, subtitle)
    record = next((workspace/'segment-delivery').glob('assembly-*.json'))
    value = json.loads(record.read_text(encoding='utf-8'))
    legacy_binding = first['exports']['burned_video']['input_fingerprint']
    legacy = record.with_name(f'assembly-{legacy_binding[:20]}.json')
    assert legacy != record
    record.rename(legacy)
    value['input_fingerprint'] = legacy_binding
    legacy.write_text(json.dumps(value), encoding='utf-8')
    job = manager._load('segment-case')
    job['exports']['burned_video']['status'] = 'failed'
    manager._save(job)
    assert run_final(manager, video, subtitle)['video_parts_current']
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 4
    manager._save(job)
    assert run_final(manager, video, subtitle)['video_parts_current']
    assert len(joins) == 1 and len(encodes) == 2
    assert legacy.is_file()


@pytest.mark.parametrize('change', ['subtitle', 'video', 'profile', 'hardware', 'segments'])
def test_render_input_changes_rebuild_full_video(setup, monkeypatch, change):
    manager, workspace, video, subtitle, encodes = setup
    joins = track_joins(monkeypatch)
    first = run_final(manager, video, subtitle)
    original = first['artifacts']['final.zh.burned.mp4']
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    if change == 'subtitle':
        subtitle.write_text(subtitle.read_text(encoding='utf-8').replace('你好', '您好'), encoding='utf-8')
    elif change == 'video':
        video.write_bytes(b'new synthetic source')
    elif change == 'profile':
        job['options']['burn_profile'] = 'fast'
    elif change == 'hardware':
        job['options']['hardware_decode'] = True
    elif change == 'segments':
        job['options']['segment_seconds'] = 600
    manager._save(job)
    second = run_final(manager, video, subtitle)
    assert second['video_parts_current']
    assert len(joins) == 2 and len(encodes) > 2
    assert second['artifacts']['final.zh.burned.mp4'] != original
    assert Path(original).is_file()


@pytest.mark.parametrize('damage', ['output', 'json', 'binding'])
def test_bad_assembly_cache_is_preserved_and_rebuilt(setup, monkeypatch, damage):
    manager, workspace, video, subtitle, encodes = setup
    joins = track_joins(monkeypatch)
    first = run_final(manager, video, subtitle)
    record = next((workspace/'segment-delivery').glob('assembly-*.json'))
    if damage == 'output':
        Path(first['artifacts']['final.zh.burned.mp4']).write_bytes(b'corrupt full video')
    elif damage == 'json':
        record.write_text('{', encoding='utf-8')
    else:
        value = json.loads(record.read_text(encoding='utf-8'))
        value['input_fingerprint'] = 'wrong-binding'
        record.write_text(json.dumps(value), encoding='utf-8')
    previous = record.read_bytes()
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    assert run_final(manager, video, subtitle)['video_parts_current']
    assert len(joins) == 2 and len(encodes) == 2
    copies = list(record.parent.glob(record.name+'.previous-*'))
    assert len(copies) == 1 and copies[0].read_bytes() == previous


@pytest.mark.parametrize('change', ['subtitle', 'generation', 'cancel'])
def test_cache_reuse_keeps_current_publication_guards(setup, monkeypatch, change):
    manager, workspace, video, subtitle, encodes = setup
    first = run_final(manager, video, subtitle)
    output = Path(first['artifacts']['final.zh.burned.mp4'])
    actual = delivery._file_sha
    changed = [False]
    def change_after_hash(path):
        digest = actual(path)
        if Path(path) == output and not changed[0]:
            changed[0] = True
            if change == 'subtitle':
                subtitle.write_text(subtitle.read_text(encoding='utf-8').replace('你好','您好'), encoding='utf-8')
            elif change == 'generation':
                current = manager._load('segment-case')
                current['generation'] += 1
                current['exports']['burned_video'] = {'status': 'pending', 'input_fingerprint': 'new-attempt'}
                manager._save(current)
            else:
                manager.burn_cancel_events['segment-case'].set()
        return digest
    monkeypatch.setattr(delivery, '_file_sha', change_after_hash)
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    second = run_final(manager, video, subtitle)
    assert changed[0] and not second['burned_video_current'] and not second['video_parts_current']
    if change == 'generation':
        assert second['exports']['burned_video']['input_fingerprint'] == 'new-attempt'


def test_repacking_needs_no_new_full_assembly_storage(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    run_final(manager, video, subtitle)
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    monkeypatch.setattr(manager, '_storage_preflight', lambda *a: pytest.fail('No new full assembly needed'))
    assert run_final(manager, video, subtitle)['video_parts_current']

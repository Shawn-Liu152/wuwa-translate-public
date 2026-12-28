"""Exercise real split receipts while replacing only external media operations."""
from pathlib import Path
import json
import pytest

from pipeline import media_segments as media
from tests.test_segment_delivery_oct09 import setup, run_final
from web import segment_delivery as delivery


def synthetic_split(monkeypatch):
    calls = []
    def info(*args, **kwargs):
        return {'format': {'duration': '600'}, 'streams': [{
            'codec_type': 'video', 'codec_name': 'h264', 'width': 1920,
            'height': 1080, 'pix_fmt': 'yuv420p', 'r_frame_rate': '30/1',
            'duration': '600', 'nb_frames': '18000'}]}
    def plan(source, max_bytes, safety_margin, **kwargs):
        source = Path(source).resolve()
        stat = source.stat()
        return {'schema_version': 1, 'source': str(source), 'source_bytes': stat.st_size,
                'source_mtime_ns': stat.st_mtime_ns, 'source_info': info(),
                'max_bytes': max_bytes, 'safety_margin': safety_margin,
                'cuts_seconds': [], 'parts': [{'part': 1}]}
    def remux(command, cwd, cancelled):
        assert not cancelled()
        calls.append(Path(cwd))
        source = Path(command[command.index('-i')+1])
        (Path(cwd)/'part001.mp4').write_bytes(source.read_bytes())
    monkeypatch.setattr(media, 'plan_size_parts', plan)
    monkeypatch.setattr(media, '_probe', info)
    monkeypatch.setattr(media, '_run_cancelled', remux)
    monkeypatch.setattr(delivery, 'split_by_size', media.split_by_size)
    return calls


def fail_registration_once(manager, monkeypatch):
    save = manager._save
    pending = [True]
    def fail(job):
        if pending[0] and (job.get('exports') or {}).get('burned_video', {}).get('status') == 'completed':
            pending[0] = False
            raise OSError('synthetic registration failure')
        return save(job)
    monkeypatch.setattr(manager, '_save', fail)


def test_retry_registers_completed_parts_without_remuxing_again(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    remuxes = synthetic_split(monkeypatch)
    fail_registration_once(manager, monkeypatch)
    first = run_final(manager, video, subtitle)
    assert first['exports']['burned_video']['status'] == 'failed'
    assert len(remuxes) == 1 and len(encodes) == 2
    old_parts = list((workspace/'segment-delivery').glob('parts-*'))
    assert len(old_parts) == 1
    second = run_final(manager, video, subtitle)
    assert second['burned_video_current'] and second['video_parts_current']
    assert len(remuxes) == 1
    assert len(encodes) == 2
    assert list((workspace/'segment-delivery').glob('parts-*')) == old_parts


def completed_before_registration(setup, monkeypatch):
    manager, workspace, video, subtitle, encodes = setup
    remuxes = synthetic_split(monkeypatch)
    fail_registration_once(manager, monkeypatch)
    assert run_final(manager, video, subtitle)['exports']['burned_video']['status'] == 'failed'
    directory = next((workspace/'segment-delivery').glob('parts-*'))
    receipt = directory/'split-receipt.json'
    assembly = next((workspace/'segment-delivery').glob('assembly-*.json'))
    record = json.loads(assembly.read_text(encoding='utf-8'))
    output = manager._safe_job_path('segment-case', record['output'])
    return manager, video, subtitle, remuxes, encodes, directory, receipt, output


def test_retry_with_valid_caches_needs_no_new_assembly_storage(setup, monkeypatch):
    manager, video, subtitle, remuxes, encodes, directory, receipt, output = completed_before_registration(setup, monkeypatch)
    def unexpected(*args, **kwargs):
        pytest.fail('No new assembly is allocated when the validated file exists')
    monkeypatch.setattr(manager, '_storage_preflight', unexpected)
    assert run_final(manager, video, subtitle)['video_parts_current']
    assert len(remuxes) == 1 and len(encodes) == 2


@pytest.mark.parametrize('damage', [
    'part', 'missing-part', 'json', 'legacy', 'incomplete', 'limit',
    'source', 'count', 'traversal', 'version-float',
])
def test_invalid_cache_is_preserved_and_split_again(setup, monkeypatch, damage):
    manager, video, subtitle, remuxes, encodes, directory, receipt, output = completed_before_registration(setup, monkeypatch)
    value = json.loads(receipt.read_text(encoding='utf-8'))
    if damage == 'part':
        (directory/'part001.mp4').write_bytes(b'changed media')
    elif damage == 'missing-part':
        (directory/'part001.mp4').unlink()
    elif damage == 'json':
        receipt.write_text('{', encoding='utf-8')
    else:
        if damage == 'legacy':
            value.pop('schema_version')
            value.pop('source_file_signature')
            value['parts'][0].pop('file_signature')
        elif damage == 'incomplete':
            value['completed'] = False
        elif damage == 'limit':
            value['plan']['max_bytes'] -= 1
        elif damage == 'source':
            value['plan']['source'] = str(video)
        elif damage == 'count':
            value['plan']['parts'].append({'part': 2})
        elif damage == 'traversal':
            value['parts'][0]['file'] = '../video.mp4'
        elif damage == 'version-float':
            value['schema_version'] = 2.0
        receipt.write_text(json.dumps(value), encoding='utf-8')
    damaged_bytes = receipt.read_bytes()
    result = run_final(manager, video, subtitle)
    assert result['video_parts_current']
    assert len(remuxes) == 2 and len(encodes) == 2
    assert receipt.read_bytes() == damaged_bytes
    assert directory.exists()


def test_retry_can_reuse_a_completed_suffixed_directory(setup, monkeypatch):
    manager, video, subtitle, remuxes, encodes, directory, receipt, output = completed_before_registration(setup, monkeypatch)
    (directory/'part001.mp4').write_bytes(b'damaged old part')
    fail_registration_once(manager, monkeypatch)
    assert run_final(manager, video, subtitle)['exports']['burned_video']['status'] == 'failed'
    assert len(remuxes) == 2
    assert run_final(manager, video, subtitle)['video_parts_current']
    assert len(remuxes) == 2 and len(encodes) == 2
    assert len(list(directory.parent.glob('parts-*'))) == 2


@pytest.mark.parametrize('change', ['review', 'subtitle', 'part', 'assembly', 'cancel'])
def test_cache_never_bypasses_changes_before_registration(setup, monkeypatch, change):
    manager, video, subtitle, remuxes, encodes, directory, receipt, output = completed_before_registration(setup, monkeypatch)
    actual = delivery.load_split_receipt
    changed = [False]
    if change == 'review':
        monkeypatch.setattr(manager, 'risks', lambda *a: ([{
            'review_required': True, 'state': 'open'}] if changed[0] else []))
    def change_after_lookup(*args, **kwargs):
        result = actual(*args, **kwargs)
        if result is not None and not changed[0]:
            changed[0] = True
            if change == 'subtitle':
                subtitle.write_text(subtitle.read_text(encoding='utf-8').replace('你好', '您好'), encoding='utf-8')
            elif change == 'part':
                (directory/'part001.mp4').write_bytes(b'changed after verification')
            elif change == 'assembly':
                output.write_bytes(b'changed after verification')
            elif change == 'cancel':
                manager.burn_cancel_events['segment-case'].set()
        return result
    monkeypatch.setattr(delivery, 'load_split_receipt', change_after_lookup)
    result = run_final(manager, video, subtitle)
    assert changed[0]
    assert not result['video_parts_current'] and not result['burned_video_current']
    assert result['exports']['burned_video']['status'] in {'failed', 'stale', 'cancelled'}
    assert not result['artifacts'].get('final.part01.mp4')
    assert len(remuxes) == 1


def test_persisted_receipt_survives_manager_recreation(setup, monkeypatch):
    manager, video, subtitle, remuxes, encodes, directory, receipt, output = completed_before_registration(setup, monkeypatch)
    from web import jobs
    from web.private_cookie_store import PrivateCookieStore
    manager.close()
    restarted = jobs.JobManager(PrivateCookieStore(directory.parent/'cookies-restarted',
        legacy_jobs_root=jobs.JOBS_ROOT, enforce_os_acl=False))
    monkeypatch.setattr(restarted, '_submit_burn', lambda *a: None)
    monkeypatch.setattr(restarted, '_storage_preflight', lambda *a: {})
    try:
        assert run_final(restarted, video, subtitle)['video_parts_current']
        assert len(remuxes) == 1 and len(encodes) == 2
    finally:
        restarted.close()

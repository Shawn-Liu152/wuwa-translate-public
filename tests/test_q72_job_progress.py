"""Translation progress publication under concurrent readers and writers."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading

import pytest

from web import jobs, job_storage


class NoStore:
    def close(self):
        pass


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, 'JOBS_ROOT', tmp_path)
    monkeypatch.setattr(jobs, 'now', lambda: '2026-12-14T12:01:02+08:00')
    m = jobs.JobManager(NoStore())
    for job_id in ['progress-a', 'progress-b']:
        (tmp_path / job_id).mkdir()
        m._save(dict(id=job_id, generation=3, status='running', stage='start',
                     options={}, logs=[], inputs={'primary': 'original.srt'},
                     artifacts={str(n): f'{n}.srt' for n in range(12)},
                     config_snapshot={'path': 'snapshot'}))
    yield m
    m.close()


def advance(manager, step=2, job_id='progress-a'):
    return manager._update_if_current(
        job_id, 3, stage=f'Translating batch {step}/8', progress={'completed': step, 'total': 8},
    )


def test_no_write_for_identical_serialization_and_unchanged_sse(manager, monkeypatch):
    before = manager.job_change_snapshot()
    saved = advance(manager)
    snapshot = manager.job_change_snapshot()
    assert snapshot['progress-a'] != before['progress-a']
    assert snapshot['progress-b'] == before['progress-b']
    monkeypatch.setattr(job_storage.os, 'fsync', lambda fd: pytest.fail('redundant fsync'))
    assert advance(manager) == saved
    assert manager.job_change_snapshot() == snapshot


def test_different_updated_at_still_persists(manager, monkeypatch):
    advance(manager)
    monkeypatch.setattr(jobs, 'now', lambda: '2026-12-14T12:02:03+08:00')
    assert advance(manager)['updated_at'] == jobs.now()
    assert manager._load('progress-a')['updated_at'] == jobs.now()


@pytest.mark.parametrize('change', ['pause', 'cancel', 'generation', 'log', 'external', 'delete'])
def test_progress_does_not_hold_global_lock_and_rechecks_version(manager, monkeypatch, change):
    path = manager._path('progress-a')
    started, resume = threading.Event(), threading.Event()
    original = job_storage.os.fsync

    def delayed(fd):
        if not started.is_set():
            started.set()
            assert resume.wait(10)
        original(fd)

    monkeypatch.setattr(job_storage.os, 'fsync', delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(advance, manager)
        try:
            assert started.wait(5)
            unrelated = pool.submit(advance, manager, 4, 'progress-b')
            assert unrelated.result(timeout=4)['progress']['completed'] == 4
            if change == 'delete':
                path.unlink()
            elif change == 'external':
                data = json.loads(path.read_bytes())
                data['note'] = 'preserve manual review'
                path.write_text(json.dumps(data), encoding='utf8')
            else:
                with manager.lock:
                    record = manager._load('progress-a')
                    if change == 'generation':
                        record['generation'] += 1
                    elif change == 'log':
                        record['logs'].append({'message': 'saved', 'kind': 'info'})
                    else:
                        record['status'] = 'paused' if change == 'pause' else 'cancelled'
                    manager._save(record)
        finally:
            resume.set()
        result = pending.result(timeout=5)
    if change == 'delete':
        assert result is None and not path.exists()
    elif change in {'log', 'external'}:
        saved = manager._load('progress-a')
        assert saved['progress']['completed'] == 2
        if change == 'log':
            assert saved['logs'][0]['message'] == 'saved'
        else:
            assert saved['note'] == 'preserve manual review'
    else:
        assert result is None and 'progress' not in manager._load('progress-a')
    assert not list(path.parent.glob('job.json.*.tmp'))


@pytest.mark.parametrize('failure', ['fsync', 'replace', 'retry'])
def test_failed_progress_keeps_old_file_and_cleans_up(manager, monkeypatch, failure):
    path = manager._path('progress-a')
    old = path.read_bytes()
    original = job_storage.os.replace
    calls = []

    def blocked(*args):
        calls.append(True)
        if failure == 'retry' and len(calls) == 3:
            return original(*args)
        raise PermissionError('busy')

    monkeypatch.setattr(job_storage.time, 'sleep', lambda delay: None)
    monkeypatch.setattr(job_storage.os, 'fsync' if failure == 'fsync' else 'replace', blocked)
    if failure == 'retry':
        assert advance(manager)['progress']['completed'] == 2
        assert len(calls) == 3
    else:
        with pytest.raises(PermissionError):
            advance(manager)
        assert path.read_bytes() == old
        assert len(calls) == (1 if failure == 'fsync' else 6)
    assert not list(path.parent.glob('job.json.*.tmp'))


def test_progress_never_accepts_outside_artifacts(manager):
    path = manager._path('progress-a')
    data = json.loads(path.read_bytes())
    data['artifacts']['invalid'] = '../outside.srt'
    path.write_text(json.dumps(data), encoding='utf8')
    old = path.read_bytes()
    with pytest.raises(ValueError):
        advance(manager)
    assert path.read_bytes() == old


@pytest.mark.parametrize("mutation", ["cancelled", "note", "newer_progress"])
def test_handle_retry_rechecks_disk(manager, monkeypatch, mutation):
    path = manager._path('progress-a')
    replace = job_storage.os.replace
    attempts = []

    def busy_once(temp, dest):
        attempts.append(dest)
        if len(attempts) == 1:
            record = json.loads(path.read_bytes())
            if mutation == "cancelled":
                record['status'] = 'cancelled'
            elif mutation == "newer_progress":
                record['progress'] = {'completed': 7, 'total': 8}
            else:
                record['note'] = 'manual edit'
            path.write_text(json.dumps(record), encoding='utf8')
            raise PermissionError('file occupied')
        return replace(temp, dest)

    monkeypatch.setattr(job_storage.os, 'replace', busy_once)
    monkeypatch.setattr(job_storage.time, 'sleep', lambda _: None)
    result = advance(manager)
    current = manager._load('progress-a')
    if mutation == "note":
        assert result['progress']['completed'] == 2
        assert current['note'] == 'manual edit'
    elif mutation == "newer_progress":
        assert result is None and current['progress']['completed'] == 7
    else:
        assert result is None and current['status'] == 'cancelled'
    assert not list(path.parent.glob('job.json.*.tmp'))


@pytest.mark.skipif(job_storage.os.name != 'nt', reason='Windows file sharing semantics')
@pytest.mark.parametrize('action', ['pause', 'cancel', 'generation', 'replace', 'event', 'release'])
def test_windows_handle_contention(manager, monkeypatch, action):
    """Hold a real Windows handle without delete sharing through the first replace."""
    job = 'progress-a'
    path = manager._path(job)
    initial = path.read_bytes()
    waiting, released = threading.Event(), threading.Event()
    delays = []
    monkeypatch.setattr(manager.private_cookie_store, 'discard', lambda *_: None, raising=False)

    def backoff(delay):
        delays.append(delay)
        waiting.set()
        assert released.wait(10)

    monkeypatch.setattr(job_storage.time, 'sleep', backoff)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            with path.open('rb') as handle:
                pending = pool.submit(advance, manager)
                assert waiting.wait(5)
                assert handle.read() == initial
                assert path.read_bytes() == initial
                assert pool.submit(advance, manager, 4, 'progress-b').result(4)
            if action in ('pause', 'cancel'):
                pool.submit(getattr(manager, action), job).result(4)
            elif action == 'generation':
                manager._update(job, generation=4)
            elif action == 'replace':
                record = json.loads(initial)
                record['note'] = 'external revision'
                job_storage.atomic_json(path, record)
            elif action == 'event':
                assert manager._event_if_current(job, 3, 'info', '保留中途事件')
            intermediate = path.read_bytes()
        finally:
            released.set()
        saved = pending.result(5)
    assert delays == [0.15]
    current = manager._load(job)
    if action in ('pause', 'cancel', 'generation'):
        assert saved is None and path.read_bytes() == intermediate
        assert current['generation'] == 4 and 'progress' not in current
        assert current['status'] == dict(pause='paused', cancel='cancelled', generation='running')[action]
        assert not manager._event_if_current(job, 3, 'info', '过期事件')
    else:
        assert saved == current and current['progress']['completed'] == 2
        if action == 'replace':
            assert current['note'] == 'external revision'
        if action == 'event':
            assert current['logs'][0]['message'] == '保留中途事件'
    assert manager._event_if_current(job, 3, 'info', '进度完成') == (current['generation'] == 3)
    final = json.loads(path.read_bytes())
    sequence = [event['seq'] for event in final['logs']]
    assert sequence == list(range(1, final.get('next_event_seq', 1)))
    assert not list(path.parent.glob('job.json.*.tmp'))


def test_recover_only_published_progress_and_ignore_abandoned_temp(manager, monkeypatch):
    advance(manager)
    path = manager._path('progress-a')
    orphan = path.with_name('job.json.abandoned.tmp')
    orphan.write_bytes(b'{"progress":')
    monkeypatch.setattr(manager.private_cookie_store, 'initialize', lambda: None, raising=False)
    manager.recover_interrupted_jobs()
    recovered = path.read_bytes()
    record = json.loads(recovered)
    assert record['status'] == 'failed' and record['error_code'] == 'interrupted'
    assert record['progress']['completed'] == 2 and record['generation'] == 4
    assert record['logs'][-1]['seq'] == 1 and record['next_event_seq'] == 2
    assert advance(manager) is None
    manager.recover_interrupted_jobs()
    assert path.read_bytes() == recovered
    assert set(manager.job_change_snapshot()) == {'progress-a', 'progress-b'}


@pytest.mark.parametrize('collisions', [3, 4])
def test_same_size_external_edits_during_rebase(manager, monkeypatch, collisions):
    """A matching mtime and size do not prove that a progress update is current."""
    path = manager._path('progress-a')
    manager._update('progress-a', note='edit-0')
    stamp = path.stat()
    original = manager._commit_progress
    seen = []

    def collide(job_id, destination, raw, payload):
        assert path == destination and raw == path.read_bytes()
        assert len(raw) == stamp.st_size and path.stat().st_mtime_ns == stamp.st_mtime_ns
        seen.append(json.loads(raw)['note'])
        if len(seen) <= collisions:
            job_storage.atomic_json(path, dict(json.loads(raw), note=f'edit-{len(seen)}'))
            job_storage.os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        return original(job_id, destination, raw, payload)

    monkeypatch.setattr(manager, '_commit_progress', collide)
    result = advance(manager)
    assert seen == ['edit-0', 'edit-1', 'edit-2', 'edit-3']
    saved = manager._load('progress-a')
    assert saved['note'] == f'edit-{collisions}'
    if collisions == 3:
        assert result == saved and saved['progress']['completed'] == 2
    else:
        assert result is None and 'progress' not in saved
    assert not list(path.parent.glob('job.json.*.tmp'))

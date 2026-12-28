import threading
import pytest
from web import jobs as jobs_module
from web import downloads
from web.private_cookie_store import PrivateCookieStore
from pipeline.pipeline_manifest import PipelineCancelled


@pytest.fixture
def manager(tmp_path, monkeypatch):
    root = tmp_path / 'jobs'
    root.mkdir()
    monkeypatch.setattr(jobs_module, 'JOBS_ROOT', root)
    instance = jobs_module.JobManager(PrivateCookieStore(tmp_path / 'cookies',
        legacy_jobs_root=root, enforce_os_acl=False))
    monkeypatch.setattr(instance, '_submit', lambda *args, **kwargs: None)
    yield instance
    instance.close()


def create(manager, status='completed', **options):
    row = manager.create_from_url('https://www.youtube.com/watch?v=abcdefghijk',
        {'reference_strategy': 'youtube', 'download_video': True, **options})
    row['status'] = status
    manager._save(row)
    return row['id']


def test_background_download_failure_preserves_completed_translation(manager, monkeypatch):
    job_id = create(manager)
    def fail(*args, **kwargs):
        raise RuntimeError('No video available')
    monkeypatch.setattr(downloads, 'run_download', fail)
    manager.request_source_video(job_id)
    manager.media_futures[job_id].result(timeout=5)
    row = manager.get(job_id)
    assert row['status'] == 'completed'
    assert row['exports']['source_video']['status'] == 'failed'
    assert row.get('error') in (None, '')


def test_cancel_stops_media_without_resetting_subtitles(manager, monkeypatch):
    job_id = create(manager)
    entered = threading.Event()
    def slow(*args, **kwargs):
        entered.set()
        assert kwargs['download_subtitles'] is False
        assert kwargs['download_video'] is True
        assert entered.wait(1)
        for _ in range(100):
            if kwargs['cancel_check']():
                raise PipelineCancelled('stopped')
            threading.Event().wait(.01)
        raise AssertionError('media cancellation did not propagate')
    monkeypatch.setattr(downloads, 'run_download', slow)
    manager.request_source_video(job_id)
    assert entered.wait(2)
    manager.cancel_source_video(job_id)
    manager.media_futures[job_id].result(timeout=3)
    row = manager.get(job_id)
    assert row['status'] == 'completed'
    assert row['exports']['source_video']['status'] == 'cancelled'


def test_duplicate_requests_share_one_running_export(manager, monkeypatch):
    job_id = create(manager)
    entered = threading.Event()
    release = threading.Event()
    calls = []
    def download(*args, **kwargs):
        calls.append(args)
        entered.set()
        release.wait(2)
        raise PipelineCancelled('stopped')
    monkeypatch.setattr(downloads, 'run_download', download)
    first = manager.request_source_video(job_id)
    assert entered.wait(2)
    second = manager.request_source_video(job_id)
    assert first['exports']['source_video']['token'] == second['exports']['source_video']['token']
    release.set()
    manager.media_futures[job_id].result(timeout=3)
    assert len(calls) == 1


def test_restart_marks_only_media_and_old_runtime_interrupted(manager):
    job_id = create(manager)
    row = manager._load(job_id)
    row['exports'] = {'source_video': {'status': 'running', 'token': 'old-media'}}
    row['worker_runtime'] = {'source_video': {'state': 'running', 'lease_id': 'old-runtime'}}
    manager._save(row)
    manager.recover_interrupted_jobs()
    result = manager._load(job_id)
    assert result['status'] == 'completed'
    assert result['exports']['source_video']['status'] == 'failed'
    assert result['exports']['source_video']['error_code'] == 'interrupted'
    assert result['worker_runtime']['source_video']['state'] == 'interrupted'


def test_resolved_blank_end_does_not_invalidate_download_checkpoint(manager):
    job_id = create(manager, clip_start='01:08:00', clip_end='')
    row = manager._load(job_id)
    before = manager._download_stage_config(row)
    row['options']['clip_end_ms'] = 31804000
    assert manager._download_stage_config(row) == before
    assert before['range']['clip_end_ms'] is None


def test_force_reset_cancels_media_and_retains_its_cancelled_status(manager):
    job_id = create(manager, status='running')
    row = manager._load(job_id)
    row.setdefault('exports', {})['source_video'] = {'status': 'running', 'token': 'test'}
    manager._save(row)
    manager.media_cancel_events[job_id] = threading.Event()
    result = manager.force_reset(job_id)
    assert result['status'] == 'failed'
    assert manager.media_cancel_events[job_id].is_set()
    assert result['exports']['source_video']['status'] == 'cancelled'

"""Offline recovery regression; synthetic downloads and private temp cookies only."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import threading

import pytest
from web import jobs as jobs_module, downloads
from web.private_cookie_store import PrivateCookieStore
from pipeline.pipeline_manifest import PipelineCancelled
from web.source_media import _source_cookie_generation
from tests.test_web_api import api_client


@pytest.fixture
def manager(tmp_path, monkeypatch):
    root = tmp_path / 'jobs'
    root.mkdir()
    monkeypatch.setattr(jobs_module, 'JOBS_ROOT', root)
    instance = jobs_module.JobManager(PrivateCookieStore(tmp_path / 'cookies',
        legacy_jobs_root=root, enforce_os_acl=False))
    monkeypatch.setattr(instance, '_submit', lambda *a, **k: None)
    yield instance
    instance.close()


def create(manager, **options):
    job = manager.create_from_url('https://www.youtube.com/watch?v=abcdefghijk',
        {'reference_strategy': 'youtube', 'download_video': True, **options})
    job.update(status='completed', generation=7, progress={'completed': 3, 'total': 3})
    manager._save(job)
    (manager._workspace(job['id']) / 'paid-translation.txt').write_text('保留译文', encoding='utf-8')
    return job['id']


def test_cancel_then_immediate_retry_queues_once(manager, monkeypatch):
    job_id = create(manager)
    before = manager._load(job_id)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def download(*args, **kwargs):
        calls.append(kwargs)
        assert not kwargs['download_subtitles']
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
            assert kwargs['cancel_check']()
            raise PipelineCancelled('stopped')
        return {}
    monkeypatch.setattr(downloads, 'run_download', download)
    first = manager.request_source_video(job_id)
    assert entered.wait(3)
    old_future = manager.media_futures[job_id]
    try:
        manager.cancel_source_video(job_id)
        second = manager.request_source_video(job_id)
        third = manager.request_source_video(job_id)
        assert second['exports']['source_video']['token'] != first['exports']['source_video']['token']
        assert third['exports']['source_video']['token'] == second['exports']['source_video']['token']
        new_future = manager.media_futures[job_id]
    finally:
        release.set()
        old_future.result(timeout=5)
    new_future.result(timeout=5)
    after = manager._load(job_id)
    assert len(calls) == 2
    assert after['exports']['source_video']['status'] == 'completed'
    for key in ('generation', 'status', 'progress'):
        assert after[key] == before[key]
    # Completed jobs organize technical files; require the same sole bytes,
    # whether the existing organizer kept the file at root or moved it.
    retained = list(manager._workspace(job_id).rglob('paid-translation.txt'))
    assert len(retained) == 1
    assert retained[0].read_text(encoding='utf-8') == '保留译文'


@pytest.mark.parametrize('auth', ['chrome', 'file'])
def test_source_only_auth_retry_keeps_translation(manager, monkeypatch, auth):
    job_id = create(manager)
    before = manager._load(job_id)
    observed = []
    cookie = bytearray(b'# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsynthetic-q31\n')
    def download(*args, **kwargs):
        observed.append(kwargs)
        assert kwargs['download_subtitles'] is False
        if auth == 'file':
            assert Path(kwargs['cookies_file']).read_bytes() == cookie
            assert kwargs['cookies_from_browser'] == ''
        else:
            assert kwargs['cookies_from_browser'] == 'chrome'
        return {}
    monkeypatch.setattr(downloads, 'run_download', download)
    manager.request_source_video(job_id, youtube_auth=auth, youtube_cookie=cookie if auth == 'file' else None)
    manager.media_futures[job_id].result(timeout=5)
    after = manager._load(job_id)
    assert len(observed) == 1
    for key in ('generation', 'status', 'progress'):
        assert after[key] == before[key]
    assert 'synthetic-q31' not in json.dumps(after)
    assert not manager.private_cookie_store._pending
    if auth == 'file':
        assert not Path(observed[0]['cookies_file']).exists()


def test_recovery_frontend_offline():
    node = shutil.which('node')
    assert node
    result = subprocess.run([node, '--test', str(Path(__file__).with_name('recovery_q31.test.cjs'))],
        capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_source_auth_api_validates_and_wipes_payload(api_client, monkeypatch):
    client, manager, _ = api_client
    job_id = create(manager)
    captured = []
    def accept(job_id, **kwargs):
        captured.append(kwargs)
        return manager.get(job_id)
    monkeypatch.setattr(manager, 'request_source_video', accept)
    url = f'/api/jobs/{job_id}/exports/source-video/retry'
    assert client.post(url, data={'youtube_auth':'invalid'}).status_code == 422
    assert client.post(url, data={'youtube_auth':'file'}).status_code == 422
    assert captured == []
    response = client.post(url, data={'youtube_auth':'file', 'youtube_cookies_text':
        '# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsynthetic-q31\n'})
    assert response.status_code == 202, response.text
    assert captured[0]['youtube_auth'] == 'file'
    assert captured[0]['youtube_cookie'] == bytearray()
    assert 'synthetic-q31' not in response.text


def test_running_media_rejects_auth_change_without_mutation(manager, monkeypatch):
    job_id = create(manager)
    entered, release = threading.Event(), threading.Event()
    def download(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return {}
    monkeypatch.setattr(downloads, 'run_download', download)
    manager.request_source_video(job_id)
    assert entered.wait(3)
    try:
        with pytest.raises(ValueError):
            manager.request_source_video(job_id, youtube_auth='chrome')
        assert manager._load(job_id)['options'].get('youtube_auth', 'none') == 'none'
    finally:
        release.set()
        manager.media_futures[job_id].result(timeout=5)


def test_cookie_namespaces_cleanup_and_cancelled_queue(manager, monkeypatch):
    job_id = create(manager)
    normal_generation = manager._load(job_id)['generation']
    manager.private_cookie_store.queue(job_id, normal_generation, b'normal-job-cookie')
    old_generation = _source_cookie_generation('old-token')
    manager.private_cookie_store.queue(job_id, old_generation, b'old-media-cookie')
    entered, release = threading.Event(), threading.Event()
    blocker = manager.media_pool.submit(lambda: (entered.set(), release.wait(5)))
    assert entered.wait(2)
    try:
        first = manager.request_source_video(job_id, youtube_auth='file', youtube_cookie=b'first-media')
        first_future = manager.media_futures[job_id]
        first_generation = _source_cookie_generation(first['exports']['source_video']['token'])
        manager.cancel_source_video(job_id)
        second = manager.request_source_video(job_id, youtube_auth='file', youtube_cookie=b'second-media')
        second_generation = _source_cookie_generation(second['exports']['source_video']['token'])
        assert first_future.cancelled()
        assert first_generation < 0 and second_generation < 0
        assert not manager.private_cookie_store.has_pending(job_id, first_generation)
        assert manager.private_cookie_store.has_pending(job_id, second_generation)
        manager.private_cookie_store.discard(job_id, old_generation)
        assert manager.private_cookie_store.has_pending(job_id, second_generation)
        assert manager.private_cookie_store.has_pending(job_id, normal_generation)
        manager.cancel_source_video(job_id)
        manager.media_futures[job_id].cancel()
        assert not manager.private_cookie_store.has_pending(job_id, second_generation)
    finally:
        release.set()
        blocker.result(timeout=5)


def test_submit_failure_discards_only_owned_cookie(manager, monkeypatch):
    job_id = create(manager)
    manager.private_cookie_store.queue(job_id, 7, b'normal-cookie')
    def fail(*a, **kw):
        raise RuntimeError('synthetic submit failure')
    monkeypatch.setattr(manager.media_pool, 'submit', fail)
    with pytest.raises(RuntimeError, match='synthetic submit failure'):
        manager.request_source_video(job_id, youtube_auth='file', youtube_cookie=b'media-cookie')
    assert list(manager.private_cookie_store._pending) == [(job_id, 7)]
    assert manager._load(job_id)['exports']['source_video']['status'] == 'failed'

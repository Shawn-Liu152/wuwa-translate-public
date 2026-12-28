"""Synthetic regressions for the September workbench review findings."""
from pathlib import Path

import pytest

from tests.test_web_jobs import manager, _write_job


@pytest.mark.parametrize('language,text', [('en', 'Hello there'), ('ja', 'こんにちは、世界です'), ('ko', '안녕하세요 여러분')])
@pytest.mark.parametrize('local_whisper', [False, True])
def test_uploaded_video_survives_translation_normalization(
        manager, tmp_path, monkeypatch, language, text, local_whisper):
    inputs = {}
    for name in ['capcut_en', 'whisper_en']:
        path = tmp_path / f'{name}.srt'
        path.write_text(f'1\n00:00:00,000 --> 00:00:01,000\n{text}\n', encoding='utf-8')
        inputs[name] = path
    media = tmp_path / 'video.mp4'
    media.write_bytes(b'SYNTHETIC MEDIA ONLY')
    inputs['video'] = media
    job = manager.create(inputs, options={
        'source_language': language, 'dry_run': True,
        'local_whisper': local_whisper, 'model': 'synthetic',
    })
    saved_media = Path(job['inputs']['video'])
    monkeypatch.setattr(manager, '_submit', lambda *args: None)
    started = manager.start_translation(job['id'], '')
    assert Path(started['inputs']['video']) == saved_media
    assert saved_media.read_bytes() == b'SYNTHETIC MEDIA ONLY'


def test_resume_intent_survives_missing_key_and_manager_reload(manager, tmp_path, monkeypatch):
    job = _write_job(manager, tmp_path, status='paused', dry_run=False)
    job.update(paused_from='running', resume=False)
    manager._save(job)
    resumed = manager.resume(job['id'])
    assert resumed['status'] == 'ready_for_translation'
    # Reload through disk; no in-memory continuation flag can satisfy this.
    assert manager._load(job['id'])['resume'] is True
    monkeypatch.setattr(manager, '_submit', lambda *args: None)
    started = manager.start_translation(job['id'], 'SYNTHETIC_KEY')
    assert started['resume'] is True


def test_explicit_fresh_start_overrides_pending_resume(manager, tmp_path, monkeypatch):
    job = _write_job(manager, tmp_path, status='ready_for_translation')
    job['resume'] = True
    manager._save(job)
    monkeypatch.setattr(manager, '_submit', lambda *args: None)
    assert manager.start_translation(job['id'], '', resume=False)['resume'] is False


def test_stale_worker_cannot_forget_current_generation_secret(manager, tmp_path):
    job = _write_job(manager, tmp_path, status='running', generation=4, dry_run=False)
    manager.secrets[job['id']] = 'SYNTHETIC_NEW_KEY'
    manager._forget_secret(job['id'], generation=3)
    assert manager.secrets[job['id']] == 'SYNTHETIC_NEW_KEY'
    manager._forget_secret(job['id'], generation=4)
    assert job['id'] not in manager.secrets

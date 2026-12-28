import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pipeline.subtitle_burner import BurnCapability
from web import app as app_module
from web import jobs as jobs_module
from web.private_cookie_store import PrivateCookieStore
from web.user_settings import UserSettingsStore


class _CredentialStore:
    def read(self):
        return ""

    def write(self, _secret):
        return None

    def delete(self):
        return None


@pytest.fixture
def burn_api(tmp_path, monkeypatch):
    from pipeline import media_timeline
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda *a, **k: 2000)
    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setattr(jobs_module, "JOBS_ROOT", root)
    manager = jobs_module.JobManager(PrivateCookieStore(
        tmp_path / "private-cookies",
        legacy_jobs_root=root,
        enforce_os_acl=False,
    ))
    submissions = []
    monkeypatch.setattr(
        manager,
        "_submit_burn",
        lambda job_id, *args: submissions.append((job_id, *args)),
    )
    monkeypatch.setattr(app_module, "manager", manager)
    monkeypatch.setattr(
        app_module,
        "user_settings",
        UserSettingsStore(
            tmp_path / "settings.json",
            credential_store=_CredentialStore(),
        ),
    )
    session_token = secrets.token_urlsafe(32)
    bootstrap_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    app_module.configure_local_access(
        session_token=session_token,
        bootstrap_token=bootstrap_token,
        csrf_token=csrf_token,
        launch_challenge=secrets.token_urlsafe(32),
    )
    with TestClient(app_module.app) as client:
        response = client.post(
            "/api/session/bootstrap",
            headers={
                "origin": "http://testserver",
                "X-Subtitle-Bootstrap": bootstrap_token,
            },
        )
        assert response.status_code == 200
        client.headers["X-Subtitle-CSRF"] = csrf_token
        client.headers["X-Subtitle-Proof"] = response.json()["proof_token"]
        yield client, manager, root, submissions


def _write_deliverable_job(manager, root, *, delivery_status="deliverable"):
    job_id = "burn-api-job"
    workspace = root / job_id
    workspace.mkdir()
    video = workspace / "source.mp4"
    subtitle = workspace / "final.zh.srt"
    video.write_bytes(b"video")
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n你好\n",
        encoding="utf-8",
    )
    manager._save({
        "id": job_id,
        "created_at": jobs_module.now(),
        "updated_at": jobs_module.now(),
        "status": "completed",
        "stage": "Deliverable",
        "delivery_status": delivery_status,
        "progress": {"completed": 1, "total": 1},
        "generation": 2,
        "workspace": str(workspace),
        "inputs": {},
        "options": {"dry_run": False},
        "artifacts": {"video": str(video), subtitle.name: str(subtitle)},
        "logs": [],
        "error": None,
        "error_code": None,
    })
    return job_id


def test_cancelled_burn_waits_for_worker_before_retry_or_delete(burn_api):
    from concurrent.futures import Future
    client, manager, root, submissions = burn_api
    job_id = _write_deliverable_job(manager, root)
    client.post(f'/api/jobs/{job_id}/exports/burned-video')
    client.post(f'/api/jobs/{job_id}/exports/burned-video/cancel')
    prior = Future()
    manager.burn_futures[job_id] = prior
    with pytest.raises(ValueError, match='仍在停止'):
        manager.request_burned_video(job_id)
    with pytest.raises(ValueError, match='仍在停止'):
        manager.delete(job_id)
    with pytest.raises(ValueError, match='仍在停止'):
        manager.cleanup_preview(job_id, 'video')
    assert (root / job_id / 'source.mp4').exists()
    prior.set_result(None)
    assert manager.request_burned_video(job_id)['exports']['burned_video']['status'] == 'queued'


def test_burn_space_failure_preserves_completed_subtitles(burn_api, monkeypatch):
    from pipeline import subtitle_burner
    client, manager, root, submissions = burn_api
    job_id = _write_deliverable_job(manager, root)
    payload = manager.request_burned_video(job_id)
    fingerprint = payload['exports']['burned_video']['input_fingerprint']
    monkeypatch.setattr(jobs_module, 'MAX_JOB_DISK_BYTES', 1000)
    invoked = []
    def burn(request, **kwargs):
        kwargs['storage_check']({'source_bytes': 600, 'source_staged': False})
        invoked.append('started')
    monkeypatch.setattr(subtitle_burner, 'burn_subtitles', burn)
    folder = root / job_id
    manager._run_burned_video.__wrapped__(manager, job_id, fingerprint, folder/'source.mp4', folder/'final.zh.srt')
    current = manager.get(job_id)
    assert current['status'] == 'completed'
    assert current['exports']['burned_video']['status'] == 'failed'
    assert current['exports']['burned_video']['error_code'] == 'disk_budget_insufficient'
    assert invoked == []
    assert (folder/'final.zh.srt').exists()


def test_burn_api_queues_once_and_never_exposes_local_paths(burn_api):
    client, manager, root, submissions = burn_api
    job_id = _write_deliverable_job(manager, root)

    first = client.post(f"/api/jobs/{job_id}/exports/burned-video")
    second = client.post(f"/api/jobs/{job_id}/exports/burned-video")

    assert first.status_code == 202
    assert second.status_code == 202
    payload = first.json()
    assert payload["status"] == "completed"
    assert payload["exports"]["burned_video"]["status"] == "queued"
    assert payload["exports"]["burned_video"]["style"] == "black-outline-white-2-v1"
    assert str(root) not in first.text
    assert str(root) not in repr(payload)
    assert 'location_label' in payload['storage']
    assert len(submissions) == 1


def test_delivery_timing_waits_for_current_reviewed_downloadable_video(burn_api, monkeypatch):
    from web.delivery_timing import new_timing
    client, manager, root, _ = burn_api
    job_id = _write_deliverable_job(manager, root)
    job = manager._load(job_id)
    job.update(created_at="2026-10-05T08:00:00+08:00",
               completed_at="2026-10-05T08:10:00+08:00")
    job["delivery_timing"] = new_timing(job["created_at"])
    manager._save(job)
    queued = manager.request_burned_video(job_id)
    assert queued["delivery_metrics"]["end_to_end_seconds"] is None
    job = manager._load(job_id)
    job["exports"]["burned_video"].update(status="completed",
        queued_at="2026-10-05T08:12:00+08:00", started_at="2026-10-05T08:15:00+08:00",
        completed_at="2026-10-05T08:20:00+08:00")
    output = root / job_id / "final.zh.burned.mp4"
    output.write_bytes(b"output")
    job["artifacts"][output.name] = str(output)
    manager._save(job)
    payload = client.get(f"/api/jobs/{job_id}").json()
    assert payload["elapsed_seconds"] == 600  # Compatible subtitle ETA field.
    assert payload["delivery_metrics"]["end_to_end_seconds"] is None
    assert payload["delivery_metrics"]["video_ready"]
    assert payload["delivery_metrics"]["speed_target_verified"] is False
    assert str(root) not in repr(payload)
    # Real permission observation is later than encode completion, and cannot
    # be synthesized by polling a completed export.
    monkeypatch.setattr(jobs_module, 'now', lambda: '2026-10-05T08:30:00+08:00')
    assert manager.artifact_path(job_id, output.name) == output
    payload = client.get(f"/api/jobs/{job_id}").json()
    assert payload['delivery_metrics']['end_to_end_seconds'] == 1800
    # Artifact remains on disk but becomes stale as soon as subtitle input changes.
    (root / job_id / "final.zh.srt").write_text("edited", encoding="utf-8")
    payload = client.get(f"/api/jobs/{job_id}").json()
    assert payload["delivery_metrics"]["end_to_end_seconds"] is None
    assert not payload["delivery_metrics"]["video_ready"]
    assert not client.get(f"/api/jobs/{job_id}").json()["burned_video_current"]


def test_range_burn_uses_zero_based_subtitle_and_tracks_edits(burn_api):
    client,manager,root,submissions=burn_api
    job_id=_write_deliverable_job(manager,root)
    job=manager._load(job_id)
    folder=root/job_id
    clip=folder/'final.clip.zh.srt'
    clip.write_text('1\n00:00:00,500 --> 00:00:01,000\n你好\n',encoding='utf-8')
    job['options'].update(clip_enabled=True,clip_start_ms=5000,clip_end_ms=7000)
    job['artifacts'][clip.name]=str(clip)
    manager._save(job)
    assert manager.request_burned_video(job_id)['exports']['burned_video']['status']=='queued'
    assert submissions[-1][-1]==clip
    job=manager._load(job_id)
    job['exports']['burned_video']['status']='completed'
    burned=folder/'final.zh.burned.mp4';burned.write_bytes(b'output')
    job['artifacts'][burned.name]=str(burned)
    manager._save(job)
    assert manager._burn_export_current(job)
    clip.write_text('1\n00:00:00,500 --> 00:00:01,000\n改文\n',encoding='utf-8')
    assert not manager._burn_export_current(job)
    reviewed=folder/'final.reviewed.zh.srt';reviewed.write_text('original reviewed',encoding='utf-8')
    job['artifacts'][reviewed.name]=str(reviewed)
    assert manager._burn_subtitle_value(job,job['artifacts']) is None


def test_burn_api_rejects_review_blocked_subtitles_with_conflict(burn_api):
    client, manager, root, _ = burn_api
    job_id = _write_deliverable_job(
        manager,
        root,
        delivery_status="review_required",
    )

    response = client.post(f"/api/jobs/{job_id}/exports/burned-video")

    assert response.status_code == 409
    assert "审校" in response.json()["detail"]


def test_burn_cancel_api_does_not_cancel_translation_job(burn_api):
    client, manager, root, _ = burn_api
    job_id = _write_deliverable_job(manager, root)
    assert client.post(
        f"/api/jobs/{job_id}/exports/burned-video"
    ).status_code == 202

    response = client.post(
        f"/api/jobs/{job_id}/exports/burned-video/cancel"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "completed"
    assert payload["delivery_status"] == "deliverable"
    assert payload["exports"]["burned_video"]["status"] == "cancelled"


def test_health_exposes_public_subtitle_burn_capability(burn_api, monkeypatch):
    client, _, _, _ = burn_api
    monkeypatch.setattr(
        app_module.subtitle_burner,
        "check_burn_capability",
        lambda: BurnCapability(
            available=False,
            error_code="font_missing",
            message="未找到可用的中文字体，无法生成带字幕视频",
            ffmpeg_path="private-ffmpeg-path",
            ffprobe_path="private-ffprobe-path",
            font=None,
        ),
    )

    health = client.get("/api/health").json()

    assert health["subtitle_burn"] == {
        "available": False,
        "error_code": "font_missing",
        "message": "未找到可用的中文字体，无法生成带字幕视频",
        "style": "black-outline-white-2-v1",
    }
    assert "private-ffmpeg-path" not in str(health)
    assert "private-ffprobe-path" not in str(health)


def test_start_translation_passes_explicit_burn_after_translation(burn_api, monkeypatch):
    client, manager, root, _ = burn_api
    job_id = _write_deliverable_job(manager, root)
    loaded = manager._load(job_id)
    loaded["status"] = "ready_for_translation"
    loaded["inputs"] = {
        "primary_srt": loaded["artifacts"]["final.zh.srt"],
        "secondary_srt": loaded["artifacts"]["final.zh.srt"],
    }
    loaded["options"].update({
        "model": "saved-model",
        "base_url": "https://api.example.test/v1",
    })
    manager._save(loaded)
    observed = {}

    def fake_start(job_id, secret, translation_options):
        observed.update(translation_options)
        return manager.get(job_id)

    monkeypatch.setattr(manager, "start_translation", fake_start)

    response = client.post(
        f"/api/jobs/{job_id}/start",
        data={
            "model": "saved-model",
            "base_url": "https://api.example.test/v1",
            "api_key": "secret",
            "burn_after_translation": "true",
        },
    )

    assert response.status_code == 200
    assert observed["burn_after_translation"] is True

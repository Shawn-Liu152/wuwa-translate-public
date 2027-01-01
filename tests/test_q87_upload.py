from pathlib import Path

import pytest

from web import jobs
from web.private_cookie_store import PrivateCookieStore


@pytest.fixture
def manager(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setattr(jobs, "JOBS_ROOT", root)
    manager = jobs.JobManager(PrivateCookieStore(
        tmp_path / "private", legacy_jobs_root=root, enforce_os_acl=False,
    ))
    try:
        yield manager
    finally:
        manager.close()


def test_upload_exposes_validated_video_after_reload_and_organization(manager, tmp_path):
    files = {}
    for name in ("capcut_en", "whisper_en"):
        files[name] = tmp_path / (name + ".srt")
        files[name].write_text("1\n00:00:00,000 --> 00:00:01,000\nHello, everyone.\n")
    files["video"] = tmp_path / "clip.mp4"
    files["video"].write_bytes(b"test video")
    job = manager.create(files)
    stored = manager._load(job["id"])
    assert stored["artifacts"]["video"] == stored["inputs"]["video"]
    assert stored["artifacts"]["source.mp4"] == stored["artifacts"]["video"]
    result = manager._organize_technical_files(stored)["job"]
    manager._save(result)
    loaded = manager._load(job["id"])
    path, trim, _ = manager._burn_media_spec(loaded)
    assert path.read_bytes() == b"test video" and trim is None
    assert not Path(manager.public_job(loaded)["artifacts"]["video"]).is_absolute()


@pytest.mark.parametrize("case", ["audio", "unbound", "other", "prepared", "clip", "url"])
def test_dont_infer_a_video_from_untrusted_or_partial_inputs(manager, case):
    name = "source.wav" if case == "audio" else "source.mp4"
    job = {"id": "test123", "inputs": {"video": name}, "artifacts": {name: name}}
    if case == "unbound":
        job["artifacts"].clear()
    if case == "other":
        job["artifacts"][name] = "different.mp4"
    if case == "prepared":
        job["artifacts"]["prepared_video"] = "prepared.mp4"
    if case == "clip":
        job["options"] = {"clip_enabled": True}
    if case == "url":
        job["url"] = "https://example.invalid"
    manager._hydrate_job_paths(job["id"], job)
    assert "video" not in job["artifacts"]

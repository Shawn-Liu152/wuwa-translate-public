"""Synthetic workspace junctions only; unlink the link itself before pytest cleanup."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from web import jobs
from web.private_cookie_store import PrivateCookieStore


@pytest.fixture
def manager(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setattr(jobs, "JOBS_ROOT", root)
    instance = jobs.JobManager(PrivateCookieStore(
        tmp_path / "cookies", legacy_jobs_root=root, enforce_os_acl=False,
    ))
    yield instance
    instance.close()


def record(manager, job_id="safe", status="completed"):
    workspace = jobs.JOBS_ROOT / job_id
    workspace.mkdir(exist_ok=True)
    payload = {"id": job_id, "status": status, "generation": 1,
               "created_at": jobs.now(), "updated_at": jobs.now(),
               "options": {"dry_run": True, "model": "synthetic"},
               "inputs": {}, "artifacts": {}, "logs": [], "error": None}
    manager._save(payload)
    return payload


@pytest.fixture
def link_directory():
    links = []
    def make(link, target):
        if os.name == "nt":
            result = subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
            )
            assert result.returncode == 0, "synthetic junction creation failed"
        else:
            link.symlink_to(target, target_is_directory=True)
        links.append(link)
        return link
    yield make
    for link in reversed(links):
        if os.name == "nt":
            link.rmdir()  # Never recursively remove a junction.
        else:
            link.unlink()


def test_workspace_junction_never_loads_or_deletes_external_job(manager, tmp_path, link_directory):
    external = tmp_path / "outside"
    external.mkdir()
    payload = {"id": "linked", "status": "running", "generation": 1,
               "created_at": jobs.now(), "updated_at": jobs.now(), "inputs": {},
               "artifacts": {}, "logs": [], "options": {}}
    saved = external / "job.json"
    saved.write_text(json.dumps(payload), encoding="utf-8")
    sentinel = external / "sentinel.txt"
    sentinel.write_text("synthetic external", encoding="utf-8")
    link_directory(jobs.JOBS_ROOT / "linked", external)
    before = saved.read_bytes()
    for operation in (lambda: manager.get("linked"), lambda: manager.delete("linked")):
        with pytest.raises(ValueError, match="任务文件路径"):
            operation()
    assert manager.list() == []
    assert manager.job_change_snapshot() == {}
    manager.recover_interrupted_jobs()
    assert saved.read_bytes() == before
    assert sentinel.read_text(encoding="utf-8") == "synthetic external"
    assert manager._disk_usage() == 0


def test_inner_junction_rejected_even_when_target_is_inside_workspace(manager, link_directory):
    payload = record(manager)
    workspace = jobs.JOBS_ROOT / payload["id"]
    target = workspace / "ordinary"
    target.mkdir()
    (target / "clip.srt").write_text("synthetic", encoding="utf-8")
    link_directory(workspace / "linked", target)
    with pytest.raises(ValueError, match="任务文件路径"):
        manager._safe_job_path(payload["id"], "linked/clip.srt")
    with pytest.raises(ValueError, match="任务文件路径"):
        manager.delete(payload["id"])
    assert (target / "clip.srt").exists()


def test_job_record_file_symlink_is_not_read(manager, tmp_path):
    payload = record(manager)
    saved = jobs.JOBS_ROOT / payload["id"] / "job.json"
    external = tmp_path / "synthetic.json"
    saved.replace(external)
    try:
        saved.symlink_to(external)
    except OSError:
        external.replace(saved)
        pytest.skip("file symlink privilege unavailable; directory junction tests still run")
    try:
        with pytest.raises(ValueError, match="任务文件路径"):
            manager.get(payload["id"])
    finally:
        saved.unlink()
        external.replace(saved)

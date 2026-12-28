"""Tiny synthetic writers exercise the shared disk budget; never fill a disk."""
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from pipeline.pipeline_manifest import PipelineCancelled
from web import jobs, downloads
from pipeline import long_video, subtitle_burner
from tests.test_runtime_boundaries import manager, record


def write_until_stopped(path, cancel_check):
    with path.open("ab") as target:
        for _ in range(50):
            target.write(b"x" * 16)
            target.flush()
            if cancel_check():
                raise PipelineCancelled("synthetic writer stopped")
            time.sleep(0.02)
    raise RuntimeError("synthetic writer was never stopped")


def isolate_writer_budget(manager, monkeypatch, partial):
    # Exercise the 64-byte writer boundary independently of concurrent job.json
    # diagnostics/heartbeat growth. Production still counts all task-root bytes.
    baseline = manager._disk_usage()
    monkeypatch.setattr(manager, '_disk_usage', lambda: baseline +
                        (partial.stat().st_size if partial.exists() else 0))
    monkeypatch.setattr(jobs, 'MAX_JOB_DISK_BYTES', baseline + 64)


def test_media_download_and_export_do_not_share_peak_headroom_concurrently():
    from concurrent.futures import ThreadPoolExecutor
    from web.runtime_budget import runtime_budget
    entered = threading.Event()
    release = threading.Event()
    export_entered = threading.Event()
    class Owner:
        def __init__(self):
            self.lock = threading.RLock()
            self._media_io_lock = threading.Lock()
            self._runtime_guards = {}
        def _validate_workspace_tree(self, _): pass
        def _disk_usage(self): return 0
        def _runtime_disk_limit(self): return 1000
        def _fail_disk_budget(self, *args): raise AssertionError('unexpected quota failure')
        def _runtime_media_current(self, *args): return True
        @runtime_budget('download')
        def download(self, job_id, generation=0):
            entered.set()
            assert release.wait(2)
        @runtime_budget('burn')
        def export(self, job_id, generation=0):
            export_entered.set()
    owner = Owner()
    with ThreadPoolExecutor(max_workers=2) as pool:
        download = pool.submit(owner.download, 'download')
        assert entered.wait(1)
        export = pool.submit(owner.export, 'export')
        try:
            assert not export_entered.wait(0.15)
        finally:
            release.set()
        download.result(timeout=2)
        export.result(timeout=2)
    assert export_entered.is_set()
    assert owner._runtime_guards == {}


def test_translation_writer_stops_on_budget_and_preserves_paid_manifest(manager, monkeypatch):
    payload = record(manager, status="queued")
    workspace = jobs.JOBS_ROOT / payload["id"]
    source = workspace / "source.srt"
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\nsynthetic\n", encoding="utf-8")
    payload["inputs"] = {"primary_srt": str(source), "secondary_srt": str(source)}
    manager._save(payload)
    manifest = workspace / "final.zh.srt.manifest.json"
    saved = json.dumps({"batches": {"0": {"state": "success", "results": [{"id": 1}]}}}).encode()
    manifest.write_bytes(saved)
    monkeypatch.setattr(manager, "_ensure_config_snapshot", lambda *_: str(workspace))
    partial = workspace / "synthetic.part"
    isolate_writer_budget(manager, monkeypatch, partial)
    def run(**kwargs):
        write_until_stopped(partial, kwargs["cancel_check"])
    monkeypatch.setattr(long_video, "run_long_video", run)
    manager._run(payload["id"], "synthetic", 1)
    state = manager._load(payload["id"])
    assert state["status"] == "failed"
    assert state["error_code"] == "disk_budget_exceeded"
    assert manifest.read_bytes() == saved
    assert partial.stat().st_size < 800
    assert not (workspace / "final.zh.srt").exists()


def test_aggregate_task_budget_counts_growth_outside_the_writer(manager, monkeypatch):
    from web.runtime_budget import runtime_budget
    payload = record(manager, status='queued')
    workspace = jobs.JOBS_ROOT/payload['id']
    before = manager._disk_usage()
    other = workspace/'unrelated-diagnostic.bin'
    other.write_bytes(b'x'*80)
    assert manager._disk_usage() >= before+80
    monkeypatch.setattr(jobs, 'MAX_JOB_DISK_BYTES', before+64)
    entered = []
    @runtime_budget('pipeline')
    def worker(owner, job_id, generation):
        entered.append(True)
    worker(manager, payload['id'], 1)
    assert not entered
    assert other.read_bytes() == b'x'*80
    assert manager._load(payload['id'])['error_code'] == 'disk_budget_exceeded'


def test_download_writer_stops_on_budget_and_preserves_partial(manager, monkeypatch):
    payload = record(manager, status="queued")
    payload["url"] = "https://www.youtube.com/watch?v=synthetic"
    manager._save(payload)
    workspace = jobs.JOBS_ROOT / payload["id"]
    partial = workspace / "synthetic.part"
    isolate_writer_budget(manager, monkeypatch, partial)
    def download(*args, **kwargs):
        write_until_stopped(partial, kwargs["cancel_check"])
    monkeypatch.setattr(downloads, "run_download", download)
    manager._run_download(payload["id"], "", 1)
    state = manager._load(payload["id"])
    assert state["status"] == "failed"
    assert state["error_code"] == "disk_budget_exceeded"
    assert 64 < partial.stat().st_size < 800


def test_burn_writer_budget_failure_is_not_overwritten_by_cancelled(manager, monkeypatch):
    payload = record(manager)
    fingerprint = "synthetic-fingerprint"
    payload["exports"] = {"burned_video": {"status": "queued", "input_fingerprint": fingerprint}}
    manager._save(payload)
    workspace = jobs.JOBS_ROOT / payload["id"]
    video = workspace / "video.mp4"
    subtitle = workspace / "final.zh.srt"
    video.write_bytes(b"synthetic")
    subtitle.write_text("synthetic", encoding="utf-8")
    partial = workspace / "synthetic-burn.part"
    isolate_writer_budget(manager, monkeypatch, partial)
    def burn(request, **kwargs):
        try:
            write_until_stopped(partial, kwargs["cancel_check"])
        except PipelineCancelled:
            raise subtitle_burner.BurnError("burn_cancelled") from None
    monkeypatch.setattr(subtitle_burner, "burn_subtitles", burn)
    manager._run_burned_video(payload["id"], fingerprint, video, subtitle)
    state = manager._load(payload["id"])
    assert state["status"] == "completed"
    export = state["exports"]["burned_video"]
    assert export["status"] == "failed"
    assert export["error_code"] == "disk_budget_exceeded"
    assert 64 < partial.stat().st_size < 800


def test_snapshot_copy_checks_budget_and_retains_partial_files(manager, monkeypatch, tmp_path):
    payload = record(manager, status="queued")
    source_root = tmp_path / "config-source"
    data = source_root / "data"
    data.mkdir(parents=True)
    for name in ("alias.json", "music.txt", "prompt_template.txt", "tricky_terms.json",
                 "ja_person_terms.json", "ja_place_terms.json", "ko_person_terms.json"):
        (data / name).write_bytes(b"x" * 4096)
    sqlite3.connect(data / "glossary.db").close()
    monkeypatch.setattr(jobs, "ROOT", source_root)
    monkeypatch.setattr(jobs, "MAX_JOB_DISK_BYTES", manager._disk_usage() + 1024)
    from web.runtime_budget import runtime_budget
    @runtime_budget("pipeline")
    def snapshot(instance, job_id, generation):
        return instance._ensure_config_snapshot(job_id, generation)
    snapshot(manager, payload["id"], 1)
    state = manager._load(payload["id"])
    assert state["error_code"] == "disk_budget_exceeded"
    snapshots = list((jobs.JOBS_ROOT / payload["id"] / "config").iterdir())
    assert len(snapshots) == 1
    assert (snapshots[0] / "alias.json").exists()
    assert not (snapshots[0] / "music.txt").exists()
    assert "config_snapshot" not in state


def test_burner_keeps_staged_files_when_budget_requires_retention(monkeypatch, tmp_path):
    video = tmp_path / "synthetic.mp4"
    video.write_bytes(b"synthetic video")
    subtitle = tmp_path / "final.zh.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\n合成\n", encoding="utf-8")
    font = tmp_path / "font.ttf"
    font.write_bytes(b"synthetic font")
    monkeypatch.setattr(subtitle_burner, "check_burn_capability", lambda: subtitle_burner.BurnCapability(
        True, None, None, "fake-ffmpeg", "fake-ffprobe", subtitle_burner.FontChoice("Synthetic", font)
    ))
    monkeypatch.setattr(subtitle_burner, "_probe_video", lambda *_: (1280, 720, 1.0))
    monkeypatch.setattr(subtitle_burner, "select_encoder", lambda *_, **kwargs: subtitle_burner.EncoderChoice("libx264", False))
    def ffmpeg(*args, **kwargs):
        (kwargs["cwd"] / "output.tmp.mp4").write_bytes(b"partial")
        raise subtitle_burner.BurnError("burn_cancelled")
    monkeypatch.setattr(subtitle_burner, "_run_ffmpeg", ffmpeg)
    output = tmp_path / "final.zh.burned.mp4"
    with pytest.raises(subtitle_burner.BurnError):
        subtitle_burner.burn_subtitles(
            subtitle_burner.BurnRequest(video, subtitle, output),
            retain_partial_check=lambda: True,
        )
    staged = list(tmp_path.glob(".subtitle-burn-*"))
    assert len(staged) == 1
    assert (staged[0] / "output.tmp.mp4").read_bytes() == b"partial"
    assert video.read_bytes() == b"synthetic video"
    assert not output.exists()


def test_manager_close_stops_running_pipeline_without_erasing_manifest(manager, monkeypatch):
    payload = record(manager, status="queued")
    workspace = jobs.JOBS_ROOT / payload["id"]
    source = workspace / "source.srt"
    source.write_text("synthetic", encoding="utf-8")
    payload["inputs"] = {"primary_srt": str(source), "secondary_srt": str(source)}
    manager._save(payload)
    manifest = workspace / "paid.manifest.json"
    manifest.write_text("synthetic paid-batch evidence", encoding="utf-8")
    entered = threading.Event()
    stopped = threading.Event()
    monkeypatch.setattr(manager, "_ensure_config_snapshot", lambda *_: str(workspace))
    def pipeline(**kwargs):
        entered.set()
        for _ in range(100):
            if kwargs["cancel_check"]():
                stopped.set()
                raise PipelineCancelled("closing")
            time.sleep(0.02)
        raise RuntimeError("close did not stop worker")
    monkeypatch.setattr(long_video, "run_long_video", pipeline)
    future = manager._submit(payload["id"], manager._run, payload["id"], "synthetic", 1)
    assert entered.wait(1)
    started = time.monotonic()
    manager.close()
    assert time.monotonic() - started < 0.7
    assert stopped.is_set() and future.done()
    assert manifest.read_text(encoding="utf-8") == "synthetic paid-batch evidence"


def test_fallback_ffmpeg_merge_observes_cancellation_without_consuming_fragments(monkeypatch, tmp_path):
    fragment = tmp_path / "synthetic.f123.mp4"
    fragment.write_bytes(b"synthetic video fragment")
    monkeypatch.setattr(downloads, "_installed_tool", lambda *_: "synthetic-ffmpeg")
    stopped = []
    started = []
    class Process:
        returncode = None
        def poll(self):
            return self.returncode
        def terminate(self):
            stopped.append(True)
            self.returncode = -1
        def wait(self, timeout=None):
            return self.returncode
        def kill(self):
            self.terminate()
    def start(*_args, **_kwargs):
        started.append(True)
        return Process()
    monkeypatch.setattr(downloads.subprocess, "Popen", start)
    with pytest.raises(PipelineCancelled):
        downloads._merge_with_ffmpeg(tmp_path, "synthetic", cancel_check=lambda: True)
    assert started == []
    assert stopped == []
    assert fragment.read_bytes() == b"synthetic video fragment"

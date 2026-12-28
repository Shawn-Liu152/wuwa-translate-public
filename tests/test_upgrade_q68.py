"""Regression tests for q68 hot-path optimizations:
- web/downloads.py: yt-dlp SUBTITLE_PROGRESS burst throttling & cancel polling throttle
- pipeline/subtitle_burner.py: FFmpeg progress-block cancel_check throttling
- web/jobs.py & web/segment_delivery.py: _load_raw_job_unlocked, duplicate _load elimination, and no-op progress skip
"""
import io
import json

from pipeline import subtitle_burner as burner
from web import downloads
from web import jobs as jobs_module


def test_downloads_throttles_progress_emit_storm_preserves_100pct_and_non_progress(tmp_path, monkeypatch):
    fake_now = [100.0]
    emitted = []
    cancel_calls = []

    def fake_monotonic():
        return fake_now[0]

    monkeypatch.setattr(downloads.time, "monotonic", fake_monotonic)
    output = tmp_path / "dl"

    class _BurstProc:
        def __init__(self, cmd, **_kw):
            lines = ["[info] Starting download\n"]
            for pct in range(1, 51):
                lines.append(f"SUBTITLE_PROGRESS {pct:.1f}% | 12.0MiB/s | ETA 00:30\n")
            lines.append("SUBTITLE_PROGRESS 100.0% | 12.0MiB/s | ETA 00:00\n")
            lines.append("[info] Finished download\n")
            self.stdout = io.StringIO("".join(lines))
            self.returncode = 0
            output.mkdir(exist_ok=True)
            (output / "Y9jXmDNEnIU.jpg").write_bytes(b"jpg")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(downloads.subprocess, "Popen", _BurstProc)

    downloads.run_download(
        "https://www.youtube.com/watch?v=Y9jXmDNEnIU",
        str(output),
        download_video=False,
        download_subtitles=False,
        download_thumbnail=True,
        emit=emitted.append,
        cancel_check=lambda: (cancel_calls.append(fake_now[0]) or False),
    )

    # All non-progress lines + first progress line + 100.0% completion line must be emitted;
    # the 49 intermediate burst progress lines within <0.8s must be throttled.
    assert "[info] Starting download" in emitted
    assert "[info] Finished download" in emitted
    progress_lines = [line for line in emitted if line.startswith("下载进度 ")]
    assert len(progress_lines) == 2
    assert "1.0%" in progress_lines[0]
    assert "100.0%" in progress_lines[1]
    # Cancel check ran only on outer entry + capture entry (2 calls instead of 54).
    assert len(cancel_calls) <= 3


def test_run_ffmpeg_throttles_cancel_checks_across_12line_progress_burst(tmp_path, monkeypatch):
    fake_now = [200.0]
    monkeypatch.setattr(burner.time, "monotonic", lambda: fake_now[0])

    # Simulate 5 FFmpeg progress blocks (60 lines total) emitted rapidly.
    stdout_lines = []
    for block in range(1, 6):
        stdout_lines.extend([
            f"frame={block * 30}\n",
            "fps=60.0\n",
            "stream_0_0_q=20.0\n",
            "bitrate=4000kbits/s\n",
            f"total_size={block * 500000}\n",
            f"out_time_us={block * 1_000_000}\n",
            f"out_time_ms={block * 1_000_000}\n",
            f"out_time=00:00:0{block}.000000\n",
            "dup_frames=0\n",
            "drop_frames=0\n",
            "speed=4.0x\n",
            "progress=continue\n",
        ])

    class _FakeFfmpeg:
        def __init__(self):
            self._reads = 0
            self.stdout = io.StringIO("".join(stdout_lines))
            self.stderr = io.StringIO("")
            self.returncode = None

        def poll(self):
            self._reads += 1
            if self._reads > 62:
                self.returncode = 0
                return 0
            return None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    monkeypatch.setattr(burner.subprocess, "Popen", lambda *a, **k: _FakeFfmpeg())
    cancel_calls = []
    progress_seen = []

    rc = burner._run_ffmpeg(
        ["ffmpeg"],
        cwd=tmp_path,
        duration_seconds=10.0,
        on_progress=progress_seen.append,
        cancel_check=lambda: (cancel_calls.append(fake_now[0]) or False),
    )
    assert rc == 0
    assert progress_seen == [10, 20, 30, 40, 50]
    # 60 lines processed within <0.2s must NOT trigger 60 cancel_check calls!
    assert len(cancel_calls) <= 3, f"expected throttled cancel checks, got {len(cancel_calls)}"


def test_segment_cancelled_and_generation_current_skip_heavy_load(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_module, "JOBS_ROOT", tmp_path)
    manager = jobs_module.JobManager()
    job_id = "jobq6801"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    record = job_dir / "job.json"
    record.write_text(
        json.dumps({
            "id": job_id,
            "generation": 3,
            "status": "completed",
            "exports": {"burned_video": {"input_fingerprint": "fp-1", "status": "running"}},
        }),
        encoding="utf-8",
    )

    load_calls = []
    orig_load = manager._load

    def counted_load(jid):
        load_calls.append(jid)
        return orig_load(jid)

    monkeypatch.setattr(manager, "_load", counted_load)

    # Without fingerprint, _segment_cancelled & _segment_generation_current do ZERO heavy _load() calls.
    assert manager._segment_generation_current(job_id, 3) is True
    assert manager._segment_cancelled(job_id, 3, fingerprint=None) is False
    assert load_calls == []

    # Wrong fingerprint rejects immediately via raw JSON with ZERO heavy _load() calls.
    assert manager._segment_cancelled(job_id, 3, fingerprint="fp-stale") is True
    assert load_calls == []

    # Cancelled status rejects immediately with ZERO heavy _load() calls.
    record.write_text(
        json.dumps({"id": job_id, "generation": 3, "status": "cancelled"}),
        encoding="utf-8",
    )
    assert manager._segment_cancelled(job_id, 3, fingerprint="fp-1") is True
    assert load_calls == []

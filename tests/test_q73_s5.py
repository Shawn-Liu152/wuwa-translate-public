"""q73 opt-in experiments: offline only, no project data or model access."""
import json
import os
import threading

import pytest

from pipeline import pipeline_manifest as pm
from pipeline.display_cues import render_final_subtitles, balance_display_layout
from pipeline.parser.srt_parser import Subtitle, save_srt, parse_srt
from pipeline.postprocess.validate import validate_display_cues
from pipeline.subtitle_burner import style_for_resolution, write_ass


def cue(text):
    return Subtitle(1, "00:00:00,000", "00:00:01,000", text)


def test_layout_opt_in_roundtrip_and_speed_diagnosis(tmp_path):
    source = [cue("这是需要保留的黎那汐塔，接着看版本2.4.1与影像修正")]
    baseline = render_final_subtitles(source)
    diag = []
    layout = render_final_subtitles(source, layout="balanced-v1", diagnostics=diag)
    assert baseline[0].text == source[0].text == layout[0].text.replace("\n", "")
    assert layout[0].text.count("\n") == 1 and "2.4.1" in layout[0].text
    assert "黎那汐塔" in layout[0].text
    assert layout == render_final_subtitles(layout, layout="balanced-v1")
    assert [d["cue_id"] for d in diag] == [1]
    assert diag[0]["flags"] == ["fast_reading"] and diag[0]["extra_ms_for_14_cps"] > 0
    assert (layout[0].start, layout[0].end) == (source[0].start, source[0].end)
    assert len(validate_display_cues(layout).warnings) == 1
    srt, ass = tmp_path / "demo.srt", tmp_path / "demo.ass"
    save_srt(str(srt), layout)
    assert parse_srt(str(srt)) == layout
    write_ass(srt, ass, style_for_resolution(1920, 1080, font_name="Microsoft YaHei"))
    assert ass.read_text(encoding="utf-8").count(r"\N") == 1
    with pytest.raises(ValueError):
        render_final_subtitles(source, layout="missing-version")


@pytest.mark.parametrize("text", [
    "今" * 23, "再" * 45, "很长的已有换行" + "语" * 20 + "\n不覆盖",
    "版本号：" + "2.1." * 6 + "3", "原文 " + "https://example.com/if?x=2.4.1",
    "文字中有{\\an8}排版代码，需要保持原来完整样式不变",
    "甲" * 11 + "和光同尘" + "乙" * 10,
])
def test_no_safe_break_keeps_width_warning(text):
    out, diags = balance_display_layout([cue(text)], protected_terms=("甲和光同尘",))
    assert out[0].text == text
    assert "unresolved_width" in diags[0]["flags"]


def seed():
    return {"schema_version": 1, "entries": [{"id": 1}], "batches": {},
            "status": "running", "options": {}, "artifacts": {}}


def test_version_guard_no_legacy_overwrite(tmp_path):
    path = tmp_path / "old.json"
    pm.save_manifest(path, seed())
    old = path.read_bytes()
    with pytest.raises(FileExistsError):
        pm.JournalManifestWriter.create(path, seed())
    with pytest.raises(ValueError):
        pm.JournalManifestWriter.resume(path)
    assert path.read_bytes() == old
    journal = tmp_path / "new.json"
    w = pm.JournalManifestWriter.create(journal, seed())
    assert pm.load_manifest(journal)["entries"] == [{"id": 1}]
    with pytest.raises(ValueError, match="storage mismatch"):
        pm.manifest_storage_for_job(journal, "legacy", resume=True)
    w.manifest["entries"][0]["id"] = 2
    with pytest.raises(ValueError):
        w.flush(force=True)
    with pytest.raises(RuntimeError):
        w.set_batch("0", "running")
    assert pm.JournalManifestWriter.load(journal)["entries"] == [{"id": 1}]


def test_failure_retry_partial_success_and_top_level(tmp_path):
    path = tmp_path / "test.json"
    w = pm.JournalManifestWriter.create(path, seed(), checkpoint_every=3)
    partial = [{"id": 1, "translated": "内容"}]
    for state, expected in zip(("running", "failed", "running", "pending", "running", "success"),
                               (1, 1, 2, 2, 3, 3)):
        extras = {"error": "private-error-material"} if state == "failed" else {}
        w.set_batch("0", state, ids=[1, 2], results=partial, **extras)
        disk = pm.JournalManifestWriter.load(path)
        assert disk == w.manifest
        assert disk["batches"]["0"]["attempts"] == expected
        assert pm.partial_batch_results(disk, "0") == partial
        assert pm.successful_batch_results(disk, "0") is None
        assert "private-error-material" not in w._wal.read_text(encoding="utf8")
        w = pm.JournalManifestWriter.resume(path, checkpoint_every=3)
    w.manifest["status"] = "failed"
    w.manifest["metrics"] = {"calls": 3}
    w.flush(force=True)
    assert pm.JournalManifestWriter.load(path) == w.manifest


def test_sync_failure_blocks_dispatch_and_forces_reopen(tmp_path, monkeypatch):
    path = tmp_path / "test.json"
    w = pm.JournalManifestWriter.create(path, seed())
    sent = []
    def fail(_):
        raise OSError("simulated disk failure")
    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError):
        w.set_batch("0", "running", ids=[1])
        sent.append("paid")
    assert not sent
    with pytest.raises(RuntimeError):
        w.flush(force=True)


def test_checkpoint_replace_failure_recovers_old_segment(tmp_path, monkeypatch):
    path = tmp_path / "test.json"
    w = pm.JournalManifestWriter.create(path, seed())
    w.set_batch("0", "running")
    original = os.replace
    def fail_at_checkpoint(src, dst):
        if dst == path:
            raise PermissionError("simulated exclusive handle")
        original(src, dst)
    monkeypatch.setattr(os, "replace", fail_at_checkpoint)
    with pytest.raises(PermissionError):
        w.checkpoint()
    assert pm.JournalManifestWriter.load(path) == w.manifest


@pytest.mark.parametrize("mode", ["checksum", "sequence", "header", "missing", "checkpoint"])
def test_corruption_is_not_a_torn_tail(tmp_path, mode):
    path = tmp_path / "test.json"
    w = pm.JournalManifestWriter.create(path, seed())
    w.set_batch("0", "running")
    w.set_batch("0", "success")
    header, first, second = w._wal.read_bytes().splitlines(keepends=True)
    if mode == "checksum":
        w._wal.write_bytes(header + first + second.replace(b"success", b"failure"))
    elif mode == "sequence":
        w._wal.write_bytes(header + second)
    elif mode == "header":
        w._wal.write_bytes(first + second)
    elif mode == "missing":
        w._wal.unlink()
    else:
        obj = json.loads(path.read_bytes())
        obj["checkpoint"]["manifest"]["entries"] = []
        path.write_text(json.dumps(obj), encoding="utf8")
    with pytest.raises((ValueError, FileNotFoundError)):
        pm.JournalManifestWriter.resume(path)


def test_concurrent_workers_one_lock(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    path = tmp_path / "test.json"
    w = pm.JournalManifestWriter.create(path, seed(), lock=threading.RLock(), checkpoint_every=7)
    def worker(i):
        w.set_batch(str(i), "running", ids=[i])
        w.set_batch(str(i), "success", ids=[i], results=[{"id": i, "translated": "已译"}])
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(20)))
    assert w.manifest == pm.JournalManifestWriter.load(path)
    assert pm.summarize_manifest_metrics(w.manifest)["successful_batches"] == 20

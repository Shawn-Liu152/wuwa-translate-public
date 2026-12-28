"""Round 1 journal + published visual layout. Synthetic, no real provider."""
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from pipeline import long_video, main
from pipeline import pipeline_manifest as pm
from pipeline.display_cues import balance_display_layout
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.translate.llm import TranslateResult
from tests.test_dynamic_queue_oct07 import _pipeline_fixture
from tests.test_source_freeze_q21 import _fixture

B8 = pm.B8_FORMAT


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _active(path):
    generation = json.loads(path.read_bytes())["checkpoint"]["generation"]
    return path.with_name(f"{path.name}.{generation}.wal")


def _seeds(tmp_path):
    path = tmp_path / "final.round1.zh.srt.manifest.json"
    source = tmp_path / "input.srt"
    source.write_bytes(b"synthetic")
    return path, pm.create_manifest(str(source), {"model": "local"}, [{"id": 1}])


def _run(source, output, kwargs, **extra):
    return main.run_pipeline(str(source), str(output), **{**kwargs, **extra})


def test_round_one_b8_callback_dispatch_and_auto_resume(tmp_path, monkeypatch):
    _, source, output, path, calls, opts = _pipeline_fixture(tmp_path, monkeypatch)
    opts.update(translation_parallelism=1, manifest_storage=B8)
    monkeypatch.setattr(main.Config, "LLM_PREFLIGHT_ENABLED", True)

    class Translator:
        def preflight(self):
            assert pm.load_manifest(path)["preflight_pending"]
            calls.append("preflight")

        def translate(self, batch, **kwargs):
            key = str(batch[0].id - 1)
            item = pm.load_manifest(path)["batches"][key]
            assert item["state"] == "running" and item["dispatch_pending"]
            calls.append(key)
            return [TranslateResult(id=row.id, original=row.text,
                                    translated=f"译文{row.id}") for row in batch]

    def callback(payload):
        row = pm.load_manifest(path)["batches"][payload["batch_id"]]
        assert row["state"] == "success" and not row["dispatch_pending"]

    monkeypatch.setattr(main, "create_translator", lambda **_: Translator())
    assert _run(source, output, opts, batch_ready_callback=callback) == 0
    assert calls == ["preflight", "0", "1", "2", "3", "4"]
    assert _active(path).exists()
    state = pm.load_manifest(path)
    assert state["status"] == "completed" and state["artifacts"]["output"]["sha256"] == _digest(output)
    calls.clear()
    opts.pop("manifest_storage")
    assert _run(source, output, opts, resume=True, batch_ready_callback=callback) == 0
    assert not calls and pm.load_manifest(path)["metrics"]["successful_batches"] == 5
    assert json.loads(path.read_bytes())["storage_format"] == B8
    before = (_digest(path), _digest(_active(path)))
    for bad in (dict(resume=True, manifest_storage="legacy"), dict(fresh=True),
                dict(resume=True, batch_size=2), dict(resume=False)):
        with pytest.raises(ValueError):
            _run(source, output, opts, **bad)
        assert not calls and before == (_digest(path), _digest(_active(path)))


def test_schema_one_is_not_migrated_by_b8(tmp_path, monkeypatch):
    _, source, output, path, calls, opts = _pipeline_fixture(tmp_path, monkeypatch)
    assert _run(source, output, opts) == 0
    before = _digest(path)
    assert pm.load_manifest(path)["schema_version"] == 1
    calls.clear()
    for flags in (dict(resume=True), dict(fresh=True), dict(resume=False)):
        with pytest.raises(ValueError, match="storage mismatch"):
            _run(source, output, opts, manifest_storage=B8, **flags)
        assert _digest(path) == before and not calls
    assert not list(tmp_path.glob("*.wal"))


@pytest.mark.parametrize("what", ["preflight", "translation", "crash"])
def test_missing_receipt_blocks_silent_retry(tmp_path, monkeypatch, what):
    _, source, output, path, calls, opts = _pipeline_fixture(tmp_path, monkeypatch)
    opts.update(translation_parallelism=1, manifest_storage=B8)
    monkeypatch.setattr(main.Config, "LLM_PREFLIGHT_ENABLED", True)

    class Translator:
        def preflight(self):
            if what == "preflight":
                calls.append("probe")
                raise TimeoutError("synthetic ambiguous transmission")

        def translate(self, batch, **kwargs):
            calls.append(batch[0].id)
            if what == "crash":
                raise SystemExit("simulated process cut")
            raise TimeoutError("synthetic ambiguous transmission")

    monkeypatch.setattr(main, "create_translator", lambda **_: Translator())
    if what == "translation":
        assert _run(source, output, opts) == 2
    else:
        with pytest.raises(TimeoutError if what == "preflight" else SystemExit):
            _run(source, output, opts)
    assert calls
    before = (_digest(path), _digest(_active(path)))
    calls.clear()
    with pytest.raises(ValueError, match="receipt unknown"):
        _run(source, output, opts, resume=True)
    assert not calls
    assert before == (_digest(path), _digest(_active(path)))


def test_partial_layout_reuses_paid_success_without_rebase(tmp_path, monkeypatch):
    _, source, output, path, calls, opts = _pipeline_fixture(tmp_path, monkeypatch)
    opts.update(translation_parallelism=1, manifest_storage=B8)
    def stop(payload):
        raise RuntimeError("synthetic stop")
    with pytest.raises(RuntimeError, match="synthetic stop"):
        _run(source, output, opts, batch_ready_callback=stop)
    assert calls == [[1]]
    writer = pm.JournalManifestWriter.resume(path)
    # Model hard exit before untouched batch placeholders are persisted.
    writer.manifest["batches"] = {"0": writer.manifest["batches"]["0"]}
    writer.flush(force=True)
    calls.clear()
    assert _run(source, output, opts, resume=True) == 0
    assert calls == [[2], [3], [4], [5]]
    assert not list(tmp_path.glob("*.before-rebase.bak"))


@pytest.mark.parametrize("stop", ["checkpoint", "wal", "tail", "missing", "next"])
def test_b8_proof_covers_checkpoint_and_exact_active_segment(tmp_path, monkeypatch, stop):
    primary, secondary, _, paths = _fixture(tmp_path, monkeypatch)
    path = Path(paths["round1_manifest"])
    legacy = json.loads(path.read_bytes())
    path = path.with_name("isolated.b8.manifest.json")
    paths["round1_manifest"] = str(path)
    saved = legacy.pop("batches")["0"]
    legacy.update(entries=[{"id": 1}], batches={"0": {"state": "pending"}})
    writer = pm.JournalManifestWriter.create(path, legacy)
    writer.set_batch("0", "success", ids=[1], results=saved["results"])
    wal = _active(path)
    proof = long_video._validate_paid_source_resume(paths, str(primary), str(secondary), "en")
    assert proof and {str(path), str(wal)} <= set(dict(proof.signatures))
    proof.validate()
    if stop == "checkpoint":
        path.write_bytes(path.read_bytes() + b" ")
    elif stop == "wal":
        wal.write_bytes(wal.read_bytes().replace(b"success", b"failure"))
    elif stop == "tail":
        wal.write_bytes(wal.read_bytes() + b"torn")
    elif stop == "next":
        writer.set_batch("1", "pending", ids=[2])
    else:
        wal.unlink()
    with pytest.raises(ValueError, match="冻结"):
        proof.validate()
    if stop in {"wal", "missing"}:
        with pytest.raises((ValueError, OSError)):
            pm.load_manifest(path)
        with pytest.raises(ValueError, match="冻结"):
            long_video._validate_paid_source_resume(paths, str(primary), str(secondary), "en")


def test_torn_tail_load_does_not_modify_until_explicit_resume(tmp_path):
    path, seed = _seeds(tmp_path)
    writer = pm.JournalManifestWriter.create(path, seed)
    writer.set_batch("0", "success", ids=[1])
    wal = _active(path)
    intact = wal.read_bytes()
    wal.write_bytes(intact + b"unfinished")
    state = pm.load_manifest(path)
    assert state["batches"]["0"]["state"] == "success"
    assert wal.read_bytes() == intact + b"unfinished"
    pm.JournalManifestWriter.resume(path, expected=state)
    assert wal.read_bytes() == intact


@pytest.mark.parametrize("failures", [1, 5, 6])
def test_windows_replace_contention_bound(tmp_path, monkeypatch, failures):
    path, seed = _seeds(tmp_path)
    writer = pm.JournalManifestWriter.create(path, seed)
    writer.set_batch("0", "running", ids=[1])
    before = _digest(path)
    real = os.replace
    attempts, pauses = [], []
    def collide(src, dst):
        if Path(dst) == path:
            attempts.append(src)
            if len(attempts) <= failures:
                error = PermissionError(13, "simulated shared handle")
                error.winerror = 32
                raise error
        real(src, dst)
    monkeypatch.setattr(pm.time, "sleep", pauses.append)
    monkeypatch.setattr(pm.os, "replace", collide)
    if failures < 6:
        writer.checkpoint()
        writer.set_batch("0", "success")
        assert pm.load_manifest(path)["batches"]["0"]["state"] == "success"
    else:
        with pytest.raises(PermissionError):
            writer.checkpoint()
        with pytest.raises(RuntimeError, match="reload"):
            writer.set_batch("0", "success")
        assert before == _digest(path)
        assert pm.load_manifest(path)["batches"]["0"]["state"] == "running"
    assert len(attempts) == min(failures + 1, 6)
    assert pauses == [0.15 * i for i in range(1, min(failures, 5) + 1)]


def test_non_sharing_io_failure_never_retries(tmp_path, monkeypatch):
    pauses = []
    def fail(*args):
        raise OSError(28, "simulated full disk")
    monkeypatch.setattr(pm.time, "sleep", pauses.append)
    monkeypatch.setattr(pm.os, "replace", fail)
    with pytest.raises(OSError, match="full disk"):
        pm._journal_atomic(tmp_path / "file", b"test")
    assert not pauses


@pytest.mark.parametrize("text", [
    "这是一句带很长中文内容的 English Subtitle 以及更多的解释",
    "这是一句完整内容，后面有 Mixed English 和中文字符",
    "abcdefghijk lmnopqrstuvw 我们一起看",
    "abcdefghijk lmnopqrstuvw xyzabc",
    "这次的新版本 2.4.1 需要一些长长的中英文说明",
])
def test_mixed_spaces_are_not_trimmed_or_left_next_to_break(text):
    row = Subtitle(1, "00:00:00,000", "00:00:03,000", text)
    out, warnings = balance_display_layout([row])
    result = out[0].text
    assert result.replace("\n", "") == text
    assert all(line == line.strip() for line in result.splitlines())
    if "\n" not in result:
        assert "unresolved_width" in warnings[0]["flags"]
    assert balance_display_layout(out)[0] == out


def test_explicit_display_is_publication_only(tmp_path):
    source, old, new = (tmp_path / f"{name}.srt" for name in ("input", "legacy", "new"))
    text = "这是需要保留的黎那汐塔，接着看版本2.4.1与影像修正"
    save_srt(str(source), [Subtitle(1, "00:00:00,000", "00:00:04,000", text)])
    before = _digest(source)
    long_video._publish_final(str(source), str(old))
    long_video._publish_final(str(source), str(new), display_layout="balanced-v1")
    a, b = parse_srt(str(old))[0], parse_srt(str(new))[0]
    assert "\n" not in a.text and b.text.count("\n") == 1
    assert b.text.replace("\n", "") == a.text and (a.id, a.start, a.end) == (b.id, b.start, b.end)
    assert before == _digest(source)


@pytest.mark.parametrize("entry", ["main", "long"])
def test_cli_forwards_explicit_b8_and_layout(monkeypatch, entry):
    owner = main if entry == "main" else long_video
    argv = (["translate", "fake.srt", "--dry-run"] if entry == "main"
            else ["long", "--primary-srt", "first", "--secondary-srt", "second",
                  "-o", "out", "--dry-run"])
    argv.extend(["--manifest-storage", B8, "--display-layout", "balanced-v1"])
    called = {}
    def run(**kwargs):
        called.update(kwargs)
        return 0
    monkeypatch.setattr(owner, "run_pipeline" if entry == "main" else "run_long_video", run)
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as stopper:
        owner.main()
    assert stopper.value.code == 0
    assert called["manifest_storage"] == B8 and called["display_layout"] == "balanced-v1"


def test_job_metrics_reads_active_wal_not_stale_checkpoint(tmp_path):
    from tools.summarize_job_metrics import _load_json
    path, seed = _seeds(tmp_path)
    writer = pm.JournalManifestWriter.create(path, seed)
    writer.set_batch("0", "failed", ids=[1], error="redact", error_code="translation_batch_error")
    assert _load_json(path)["batches"]["0"]["state"] == "failed"



@pytest.mark.parametrize("scenario", ["absent", "legacy", "stripped"])
def test_literal_brackets_cannot_hide_orphaned_generation(tmp_path, monkeypatch, scenario):
    _, source, output, _, calls, opts = _pipeline_fixture(tmp_path, monkeypatch)
    path = tmp_path / "[clip].json"
    opts["manifest_path"] = str(path)
    writer = pm.JournalManifestWriter.create(
        path, pm.create_manifest(str(source), {}, [{"id": 1}]))
    writer.set_batch("0", "running", ids=[1], dispatch_pending=True)
    wal = _active(path)
    if scenario == "absent":
        path.unlink()
    elif scenario == "legacy":
        path.write_text(json.dumps(writer.manifest), encoding="utf-8")
    else:
        doc = json.loads(path.read_bytes())
        del doc["storage_format"]
        path.write_text(json.dumps(doc), encoding="utf-8")
    before = _digest(wal)
    if path.exists():
        with pytest.raises(ValueError, match="B8 checkpoint"):
            pm.load_manifest(path)
    for mode in (None, B8, "legacy"):
        with pytest.raises(ValueError, match="B8 checkpoint"):
            _run(source, output, opts, resume=True, manifest_storage=mode)
    with pytest.raises(ValueError):
        pm.save_manifest(str(path), writer.manifest)
    assert not calls and before == _digest(wal)

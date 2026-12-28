"""Local synthetic receipts only. No external requests or credential access."""
import hashlib
import json
import sys

import pytest

from pipeline import b8_reconcile as rec, main, pipeline_manifest as pm
from pipeline.tools import whisper_transcribe as wt
from pipeline.translate.llm import (LLMLocalNotSent, LLMConfigurationError,
                                    OpenAICompatibleTranslator, TranslateResult)
from tests.test_dynamic_queue_oct07 import _pipeline_fixture
from tests.test_q73_integration import _seeds, _active
from tools import reconcile_b8


def _seed(tmp_path):
    path, doc = _seeds(tmp_path)
    writer = pm.JournalManifestWriter.create(str(path), doc)
    writer.manifest["preflight_pending"] = True
    writer.set_batch("0", "running", ids=[1], dispatch_pending=True)
    writer.set_batch("1", "success", ids=[2], results=[{"id": 2}])
    return path


def _proof(label):
    return hashlib.sha256(label.encode()).hexdigest()


def test_operator_disposition_one_target_only(tmp_path):
    path = _seed(tmp_path)
    before = rec.status(path)
    assert before["pending"] == ["preflight", "0"]
    with pytest.raises(ValueError):
        rec.confirm_not_charged(path, "1", before["fingerprint"], _proof("local"))
    with rec.owner(path), pytest.raises(RuntimeError):
        rec.confirm_not_charged(path, "0", before["fingerprint"], _proof("local"))
    after = rec.confirm_not_charged(path, "0", before["fingerprint"], _proof("local"))
    assert after["pending"] == ["preflight"]
    for fp, proof in [(before["fingerprint"], _proof("other")),
                      (after["fingerprint"], _proof("local")),
                      (after["fingerprint"], "bad")]:
        with pytest.raises(ValueError):
            rec.confirm_not_charged(path, "preflight", fp, proof)
        assert rec.status(path) == after
    assert not rec.confirm_not_charged(
        path, "preflight", after["fingerprint"], _proof("probe"))["pending"]
    state = pm.load_manifest(path)
    assert len(state["unbilled_confirmations"]) == 2
    assert state["batches"]["1"]["results"] == [{"id": 2}]
    assert state["batches"]["0"]["state"] == "pending"


@pytest.mark.parametrize("case", ["torn", "changed", "legacy", "malformed", "linked"])
def test_fail_closed(tmp_path, case):
    path = _seed(tmp_path)
    fp = rec.status(path)["fingerprint"]
    wal = _active(path)
    if case == "torn":
        with wal.open("ab") as out:
            out.write(b"partial")
    elif case == "changed":
        path.write_bytes(path.read_bytes() + b" ")
    elif case == "linked":
        (tmp_path / "other").hardlink_to(path)
    elif case == "legacy":
        path.write_bytes(b'{"schema_version":1}')
    else:
        writer = pm.JournalManifestWriter.resume(str(path))
        writer.set_batch("0", "failed", dispatch_pending="true")
    before = path.read_bytes(), wal.read_bytes()
    with pytest.raises(ValueError):
        rec.confirm_not_charged(path, "0", fp, _proof("test"))
    assert before == (path.read_bytes(), wal.read_bytes())


def test_status_cli_does_not_mutate(tmp_path, monkeypatch, capsys):
    path = _seed(tmp_path)
    before = list(tmp_path.iterdir())
    monkeypatch.setattr(sys, "argv", ["tool", str(path)])
    reconcile_b8.main()
    assert json.loads(capsys.readouterr().out) == rec.status(path)
    assert list(tmp_path.iterdir()) == before
    monkeypatch.setattr(sys, "argv", ["tool", str(path), "--confirm-not-charged", "0"])
    with pytest.raises(SystemExit):
        reconcile_b8.main()


@pytest.mark.parametrize("stage", ["preflight", "batch", "remote"])
def test_local_rejection_vs_unverified_receipt(tmp_path, monkeypatch, stage):
    _, src, dst, path, calls, opts = _pipeline_fixture(tmp_path, monkeypatch)
    opts.update(translation_parallelism=1, manifest_storage=pm.B8_FORMAT)
    monkeypatch.setattr(main.Config, "LLM_PREFLIGHT_ENABLED", True)

    class Fake:
        fail = True

        def preflight(self):
            if stage == "preflight" and self.fail:
                raise LLMLocalNotSent("local")

        def translate(self, batch, **kwargs):
            if self.fail:
                if stage == "remote":
                    raise LLMConfigurationError("ambiguous", status_code=400)
                raise LLMLocalNotSent("local")
            calls.extend(row.id for row in batch)
            return [TranslateResult(id=row.id, original=row.text, translated="译文")
                    for row in batch]

    adapter = Fake()
    monkeypatch.setattr(main, "create_translator", lambda **kwargs: adapter)

    def run(**flags):
        return main.run_pipeline(str(src), str(dst), **opts, **flags)

    with pytest.raises(LLMConfigurationError):
        run()
    adapter.fail = False
    opts.pop("manifest_storage")
    with rec.owner(path), pytest.raises(RuntimeError):
        run(resume=True)
    if stage == "remote":
        with pytest.raises(ValueError, match="receipt unknown"):
            run(resume=True)
        assert not calls
        snap = rec.status(path)
        rec.confirm_not_charged(path, snap["pending"][0], snap["fingerprint"], _proof("mock"))
    assert not rec.status(path)["pending"]
    assert run(resume=True) == 0
    assert sorted(calls) == [1, 2, 3, 4, 5]
    assert run(resume=True) == 0 and len(calls) == 5


def test_no_key_never_sent(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    adapter = OpenAICompatibleTranslator(api_key="", base_url="https://example.invalid")
    with pytest.raises(LLMLocalNotSent):
        adapter._request_api("test")


def test_vad_pin_and_tamper(tmp_path, monkeypatch):
    monkeypatch.setattr(wt, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "version_info", (3, 12, 14))
    assert wt._select_vad_runtime()
    folder = tmp_path / ".runtime_deps" / "vad-1.20.1" / "onnxruntime"
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_bytes(b"invalid")
    before = list(sys.path)
    assert not wt._select_vad_runtime()
    assert before == sys.path



@pytest.mark.parametrize("lang", ["ja", "ko", "en"])
def test_vad_profile_is_scoped_to_verified_portable_runtime(tmp_path, monkeypatch, lang):
    monkeypatch.setattr(wt, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "version_info", (3, 12, 14))
    assert wt._pinned_vad_options(lang) is None
    monkeypatch.syspath_prepend(str(tmp_path / ".runtime_deps" / "vad-1.20.1"))
    opts = wt._pinned_vad_options(lang)
    if lang == "en":
        assert opts is None
    else:
        assert opts == dict(threshold=0.05, speech_pad_ms=500, min_silence_duration_ms=1800)
        retry = wt._pinned_vad_options(lang, retry=True)
        assert retry["threshold"] < opts["threshold"]
        assert retry["speech_pad_ms"] >= opts["speech_pad_ms"]
        assert retry["min_silence_duration_ms"] >= opts["min_silence_duration_ms"]
    monkeypatch.setattr(sys, "version_info", (3, 11, 0))
    assert wt._pinned_vad_options(lang) is None


@pytest.mark.parametrize("args,expected", [
    ([], False), (["--no-vad"], False), (["--compatible-vad"], True),
    (["--compatible-vad", "--no-vad"], None),
    (["--compatible-vad", "--language", "en"], None),
    (["--compatible-vad", "--start", "0", "--end", "1"], None),
])
def test_portable_cli_explicit_only(monkeypatch, tmp_path, args, expected):
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"test")
    monkeypatch.setattr(wt, "_portable_vad_installed", lambda: True)
    seen = []
    monkeypatch.setattr(wt, "transcribe", lambda **kw: seen.append(kw["use_vad"]))
    monkeypatch.setattr(sys, "argv", ["asr", str(audio), "--language", "ja", *args])
    if expected is None:
        with pytest.raises(SystemExit):
            wt.main()
        assert not seen
    else:
        wt.main()
        assert seen == [expected]


def test_vad_zero_duration_preserves_text_and_real_time():
    a, b, c = "00:00:01,000", "00:00:02,000", "00:00:03,000"
    original = [wt.Subtitle(1, a, a, "お"), wt.Subtitle(2, a, b, "客様"),
                wt.Subtitle(3, b, b, "です"), wt.Subtitle(4, b, c, "次")]
    rows = wt._join_zero_duration(original, "ja")
    assert [(r.id, r.start, r.end, r.text) for r in rows] == [
        (1, a, b, "お客様です"), (2, b, c, "次")]
    assert original[1].text == "客様"
    assert wt._join_zero_duration(original, "ko")[0].text == "お 客様 です"
    with pytest.raises(ValueError):
        wt._join_zero_duration([original[0]], "ja")
    with pytest.raises(ValueError):
        wt._join_zero_duration([original[0], original[-1]], "ja")
    with pytest.raises(ValueError):
        wt._join_zero_duration([wt.Subtitle(1, b, a, "逆")], "ja")

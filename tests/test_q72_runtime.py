"""Regression cases for Windows ASR and bilingual risk evidence."""
from types import SimpleNamespace

import pytest

from pipeline.tools import whisper_transcribe as wt


@pytest.mark.parametrize("code,expected", [
    (0, True), (0xC0000005, False), (-1073741819, False), (1, True),
])
def test_vad_import_isolation(monkeypatch, code, expected):
    def launch(cmd, **kwargs):
        assert cmd[0] == wt.sys.executable and "-I" in cmd
        assert "import onnxruntime" in cmd[-1]
        assert 0 < kwargs["timeout"] <= 15
        assert kwargs["stderr"] == kwargs["stdout"] == wt.subprocess.DEVNULL
        return SimpleNamespace(returncode=code)
    monkeypatch.setattr(wt.subprocess, "run", launch)
    assert wt._vad_import_safe() is expected


@pytest.mark.parametrize("enabled,safe", [(False, False), (True, True), (True, False)])
def test_windows_vad_preserves_transcription(monkeypatch, enabled, safe):
    seen = []
    class Model:
        def __init__(self, *a, **k):
            assert k["device"] == "cuda"

        def transcribe(self, audio_path, **options):
            seen.append(options["vad_filter"])
            return iter([SimpleNamespace(start=0., end=2., text="hello", words=[])]), SimpleNamespace(duration=2.)

    monkeypatch.setattr(wt, "_preflight_cuda_runtime", lambda: None)
    monkeypatch.setattr(wt, "_vad_import_safe", lambda: (seen.append("probe"), safe)[1])
    monkeypatch.setitem(wt.sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model))
    monkeypatch.setattr(wt.sys, "platform", "win32")
    result = wt.transcribe("clip.wav", model_size="test", use_vad=enabled)
    assert [r.text for r in result] == ["hello"]
    assert seen == (["probe", safe] if enabled else [False])

def test_vad_probe_timeout_is_explicit(monkeypatch):
    def hang(*args, **kwargs):
        raise wt.subprocess.TimeoutExpired("probe", 15)
    monkeypatch.setattr(wt.subprocess, "run", hang)
    with pytest.raises(RuntimeError, match="VAD"):
        wt._vad_import_safe()

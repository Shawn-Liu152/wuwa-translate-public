"""Runtime gates: CUDA initialization, injected models and bounded discovery."""
import ctypes
import os
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import pytest
from pipeline.tools import whisper_transcribe as runtime


def test_supplied_cpu_model_skips_cuda_preflight(monkeypatch):
    preflight = Mock(side_effect=RuntimeError("GPU unavailable"))
    constructor = Mock(side_effect=AssertionError("must reuse supplied model"))
    segment = types.SimpleNamespace(text="Hello", start=0., end=1., words=[])
    model = types.SimpleNamespace(
        device="cpu",
        transcribe=lambda *a, **k: (iter([segment]), types.SimpleNamespace(duration=2.)),
    )
    monkeypatch.setattr(runtime, "_preflight_cuda_runtime", preflight)
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=constructor))
    result = runtime.transcribe("unused.wav", use_vad=False, _model=model)
    assert [row.text for row in result] == ["Hello"]
    preflight.assert_not_called()
    constructor.assert_not_called()


@pytest.mark.parametrize("entry", ["transcribe", "transcribe_segment", "transcribe_windows"])
def test_missing_gpu_dependency_stops_before_model_constructor(monkeypatch, entry):
    constructor = Mock(side_effect=AssertionError("must not reach native model"))
    monkeypatch.setattr(ctypes, "WinDLL", Mock(side_effect=OSError("missing CUDA DLL")))
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=constructor))
    with pytest.raises(RuntimeError, match="cudnn_ops64_9.dll"):
        if entry == "transcribe":
            runtime.transcribe("unused.wav")
        elif entry == "transcribe_segment":
            runtime.transcribe_segment("unused.wav", 1., 2.)
        else:
            runtime.transcribe_windows("unused.wav", [])
    constructor.assert_not_called()


def test_home_backfill_is_bounded_and_changes_only_process_environment(monkeypatch, tmp_path):
    home = tmp_path / "user-home"
    dll_dir = home / "AppData/Local/Programs/Python/Python311/Lib/site-packages/nvidia/cudnn/bin"
    dll_dir.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(sys, "path", [])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "sandbox-redirect"))
    monkeypatch.setenv("PATH", "original-process-path")
    monkeypatch.setattr(runtime, "_DLL_DIRECTORY_HANDLES", [])
    handle = object()
    add_directory = Mock(return_value=handle)
    monkeypatch.setattr(os, "add_dll_directory", add_directory)
    # The implementation has no registry or external command writes.
    import winreg
    registry_write = Mock(side_effect=AssertionError("system PATH must not change"))
    monkeypatch.setattr(winreg, "SetValueEx", registry_write)
    result = runtime._configure_nvidia_dll_paths()
    assert result == [str(dll_dir)]
    assert os.environ["PATH"] == str(dll_dir) + os.pathsep + "original-process-path"
    assert runtime._DLL_DIRECTORY_HANDLES == [handle]
    add_directory.assert_called_once_with(str(dll_dir))
    registry_write.assert_not_called()

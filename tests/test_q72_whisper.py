"""Offline child process and temporary audio ownership contracts."""
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pipeline import long_video as lv
from pipeline.tools import whisper_transcribe as wt


def test_overlapping_same_stem_and_recognition_failure(tmp_path, monkeypatch):
    first = tmp_path / 'clip.mp4'
    second = tmp_path / 'clip.webm'
    sentinel = tmp_path / 'clip_audio.wav'
    sentinel.write_bytes(b'preserve')
    files = []

    def extract(cmd, **kwargs):
        output = Path(cmd[-1])
        assert output != sentinel
        assert output not in files
        assert cmd[cmd.index('-ar') + 1] == '16000'
        assert cmd[cmd.index('-ac') + 1] == '1'
        files.append(output)
        output.write_bytes(b'audio')
        return SimpleNamespace(returncode=0)

    def recognize(audio_path, **kwargs):
        assert Path(audio_path).read_bytes() == b'audio'
        if len(files) == 1:
            monkeypatch.setattr(sys, 'argv', ['whisper', str(second)])
            wt.main()
            assert not files[1].exists() and files[0].exists()
            raise MemoryError('simulated OOM')
        return []

    monkeypatch.setattr(wt.subprocess, 'run', extract)
    monkeypatch.setattr(wt, 'transcribe', recognize)
    monkeypatch.setattr(sys, 'argv', ['whisper', str(first)])
    with pytest.raises(MemoryError):
        wt.main()
    assert len(files) == 2 and files[0].parent != files[1].parent
    assert all(not f.parent.exists() for f in files)
    assert sentinel.read_bytes() == b'preserve'


@pytest.mark.parametrize('mode', ['error', 'exit'])
def test_partial_audio_removed_on_extraction_failure(tmp_path, monkeypatch, mode):
    seen = []
    def fail(cmd, **kw):
        path = Path(cmd[-1])
        assert path.parent != tmp_path
        path.write_bytes(b'partial')
        seen.append(path)
        if mode == 'error':
            raise OSError('disk full')
        return SimpleNamespace(returncode=1, stderr='private diagnostic')
    monkeypatch.setattr(wt.subprocess, 'run', fail)
    src = str(tmp_path / 'clip.mp4')
    if mode == 'error':
        with pytest.raises(OSError):
            wt.extract_audio(src)
    else:
        assert wt.extract_audio(src) == src
    assert not seen[0].exists() and not seen[0].parent.exists()


@pytest.mark.parametrize('args', [
    ['--start', '1'], ['--start', '2', '--end', '1'],
    ['--start', 'nan', '--end', '1'], ['--windows-json', 'bad'],
])
def test_invalid_params_never_extract(tmp_path, monkeypatch, args):
    if args[-1] == 'bad':
        path = tmp_path / 'bad.json'
        path.write_text(json.dumps([dict(start=3, end=2, output='ignored')]))
        args = [args[0], str(path)]
    monkeypatch.setattr(sys, 'argv', ['whisper', 'clip.mp4', *args])
    monkeypatch.setattr(wt, 'extract_audio', lambda *a: pytest.fail('early extraction'))
    with pytest.raises(SystemExit):
        wt.main()


def _fake_child(monkeypatch, data):
    child = Mock(stdout=io.StringIO(data), returncode=0)
    child.poll.return_value = None
    monkeypatch.setattr(lv.subprocess, 'Popen', lambda *a, **kw: child)
    if lv.os.name != 'nt':
        monkeypatch.setattr(lv.os, 'killpg', child.send_signal)
    return child


@pytest.mark.parametrize('why', ['emit', 'cancel', 'check'])
def test_child_cleanup_on_interruption(monkeypatch, why):
    child = _fake_child(monkeypatch, 'Whisper loading complete\n')
    def fail(*a):
        raise LookupError('callback')
    child.wait.side_effect = [subprocess.TimeoutExpired('child', 3), 1]
    with pytest.raises(lv.PipelineCancelled if why == 'cancel' else LookupError):
        lv._run_cancellable(['offline'], cancel_check=fail if why == 'check' else lambda: why == 'cancel',
                            emit=fail)
    assert child.stdout.closed
    assert child.send_signal.called and child.kill.called
    assert all(call.kwargs.get('timeout') for call in child.wait.call_args_list)


def test_eof_wait_is_bounded(monkeypatch):
    child = _fake_child(monkeypatch, '')
    child.wait.side_effect = [subprocess.TimeoutExpired('child', 5), 1]
    with pytest.raises(subprocess.TimeoutExpired):
        lv._run_cancellable(['offline'])
    assert child.stdout.closed and child.send_signal.called
    assert all(call.kwargs.get('timeout') for call in child.wait.call_args_list)


def test_private_diagnostic_is_not_forwarded(monkeypatch):
    child = _fake_child(monkeypatch, 'Whisper loading complete\nprivate diagnostic\n')
    messages = []
    assert lv._run_cancellable(['offline'], emit=messages.append) == 0
    assert messages[0] == 'Whisper: Whisper loading complete'
    assert not any('private diagnostic' in msg for msg in messages)
    assert child.stdout.closed


def test_forward_only_known_status_summaries(monkeypatch):
    _fake_child(monkeypatch, '13:04:09 [INFO] [2/3] 识别进度: 17%\n'
                '13:04:09 [INFO] [2/3] 识别进度: 17% extra\n'
                'CUDA out of memory: private diagnostic\n')
    messages = []
    assert lv._run_cancellable(['offline'], emit=messages.append) == 0
    assert messages == ['Whisper: [2/3] 识别进度: 17%', 'Whisper: 显存或内存不足']


def test_wav_is_never_removed(tmp_path, monkeypatch):
    original = tmp_path / 'sample.wav'
    original.write_bytes(b'original')
    monkeypatch.setattr(sys, 'argv', ['whisper', str(original)])
    monkeypatch.setattr(wt, 'transcribe', lambda **kw: [])
    monkeypatch.setattr(wt, 'extract_audio', lambda *a: pytest.fail('unneeded extraction'))
    wt.main()
    assert original.read_bytes() == b'original'

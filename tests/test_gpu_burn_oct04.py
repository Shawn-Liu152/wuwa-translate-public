import io
import json
import subprocess
from pathlib import Path

import pytest
from pipeline import subtitle_burner as burner


class ProbeProcess:
    def __init__(self, code=0, stderr='', *, running=False):
        self.returncode = None if running else code
        self.code = code
        self.error = stderr
        self.stdout = io.StringIO('')
        self.stderr = io.StringIO(stderr)
        self.terminated = False
        self.killed = False
        self.waited = False
        self.running = running

    def poll(self): return self.returncode
    def communicate(self, timeout=None):
        if self.running:
            raise subprocess.TimeoutExpired('probe', timeout)
        return '', self.error
    def terminate(self): self.terminated = True; self.returncode = -15
    def kill(self): self.killed = True; self.returncode = -9
    def wait(self, timeout=None): self.waited = True; return self.returncode


def test_listed_nvenc_with_missing_driver_is_not_selected(monkeypatch, tmp_path):
    monkeypatch.setattr(burner.subprocess, 'run', lambda *a, **k:
        subprocess.CompletedProcess(a[0], 0, 'V..... h264_nvenc', ''))
    monkeypatch.setattr(burner.subprocess, 'Popen', lambda *a, **k:
        ProbeProcess(1, 'Cannot load nvcuda.dll'))
    choice = burner.select_encoder(str(tmp_path / 'ffmpeg'))
    assert choice == burner.EncoderChoice('libx264', False)


def test_real_nvenc_probe_is_cached(monkeypatch, tmp_path):
    calls = []
    def launch(command, **kwargs):
        calls.append(command)
        return ProbeProcess()
    monkeypatch.setattr(burner.subprocess, 'Popen', launch)
    path = str(tmp_path / 'ffmpeg')
    assert burner.select_encoder(path).name == 'h264_nvenc'
    assert burner.select_encoder(path).name == 'h264_nvenc'
    assert len(calls) == 1
    assert '-frames:v' in calls[0] and 'lavfi' in calls[0]
    assert 'color=c=black:s=1280x720:r=30' in calls[0]


def test_cancelling_probe_terminates_and_reaps_process(monkeypatch, tmp_path):
    process = ProbeProcess(running=True)
    monkeypatch.setattr(burner.subprocess, 'Popen', lambda *a, **k: process)
    checks = iter([False, True])
    with pytest.raises(burner.BurnError) as caught:
        burner.probe_encoder(str(tmp_path / 'ffmpeg'), 'h264_nvenc',
            cancel_check=lambda: next(checks, True))
    assert caught.value.error_code == 'burn_cancelled'
    assert process.terminated and process.waited


def test_nvenc_quality_flags_preserve_source_fps_and_style(tmp_path):
    command = burner.build_burn_command(
        burner.BurnRequest(tmp_path / 'in.mp4', tmp_path / 'in.srt', tmp_path / 'out.mp4'),
        burner.EncoderChoice('h264_nvenc', True), tmp_path)
    assert command[command.index('-rc') + 1] == 'vbr'
    assert command[command.index('-b:v') + 1] == '0'
    assert '-r' not in command
    assert command[command.index('-vf') + 1] == 'ass=subtitles.ass:fontsdir=fonts'


def test_cancel_render_reaps_child_and_preserves_real_error(monkeypatch, tmp_path):
    process = ProbeProcess(1, 'NVENC driver failure', running=True)
    monkeypatch.setattr(burner.subprocess, 'Popen', lambda *a, **k: process)
    diagnostics = []
    with pytest.raises(burner.BurnError) as caught:
        burner._run_ffmpeg(['ffmpeg'], cwd=tmp_path, duration_seconds=10,
            on_progress=lambda _: None, cancel_check=lambda: True, diagnostics=diagnostics)
    assert caught.value.error_code == 'burn_cancelled'
    assert process.terminated and process.waited
    assert 'NVENC driver failure' in diagnostics[0]['stderr']


def test_probe_timeout_is_failure_and_child_is_reaped(monkeypatch, tmp_path):
    process = ProbeProcess(running=True)
    monkeypatch.setattr(burner.subprocess, 'Popen', lambda *a, **k: process)
    ticks = iter([0, 7, 7])
    monkeypatch.setattr(burner.time, 'monotonic', lambda: next(ticks, 7))
    result = burner.probe_encoder(str(tmp_path/'ffmpeg'), 'h264_nvenc')
    assert result.available is False and result.error_kind == 'encoder_probe_timeout'
    assert process.terminated and process.waited


def test_callback_failure_also_stops_render_process(monkeypatch, tmp_path):
    process = ProbeProcess(running=True)
    process.stdout = io.StringIO('out_time_us=1000000\n')
    monkeypatch.setattr(burner.subprocess, 'Popen', lambda *a, **k: process)
    def failed_progress(_): raise ValueError('monitor failed')
    with pytest.raises(ValueError, match='monitor failed'):
        burner._run_ffmpeg(['ffmpeg'], cwd=tmp_path, duration_seconds=10,
            on_progress=failed_progress, cancel_check=lambda: False)
    assert process.terminated and process.waited


def test_probe_errors_redact_signed_url(monkeypatch, tmp_path):
    monkeypatch.setattr(burner.subprocess, 'Popen', lambda *a, **k:
        ProbeProcess(1, 'GPU failed https://media.invalid/source?signature=private-value'))
    result = burner.probe_encoder(str(tmp_path/'ffmpeg'), 'h264_nvenc')
    assert 'GPU failed [URL]' in result.diagnostic
    assert 'private-value' not in result.diagnostic


def test_fast_exit_still_records_full_media_progress(monkeypatch, tmp_path):
    process = ProbeProcess(1, 'NVENC runtime failure')
    process.stdout = io.StringIO('out_time_us=1200000000\n')
    monkeypatch.setattr(burner.subprocess, 'Popen', lambda *a, **k: process)
    diagnostics=[]
    assert burner._run_ffmpeg(['ffmpeg'],cwd=tmp_path,duration_seconds=2000,
        on_progress=lambda _:None,cancel_check=lambda:False,diagnostics=diagnostics)==1
    assert diagnostics[0]['completed_seconds']==1200


def test_gpu_startup_failure_falls_back_and_keeps_local_receipt(monkeypatch, tmp_path):
    video=tmp_path/'video.mp4'; video.write_bytes(b'video')
    subs=tmp_path/'subs.srt'; subs.write_text('1\n00:00:00,000 --> 00:00:01,000\n测试\n', encoding='utf-8')
    font=tmp_path/'font.ttf'; font.write_bytes(b'font')
    out=tmp_path/'out.mp4'
    monkeypatch.setattr(burner, 'check_burn_capability', lambda:
        burner.BurnCapability(True, None, None, 'ffmpeg', 'ffprobe', burner.FontChoice('TestFont',font)))
    monkeypatch.setattr(burner, '_probe_video', lambda *a: (1280,720,1.0))
    monkeypatch.setattr(burner, 'select_encoder', lambda *a, **kw: burner.EncoderChoice('h264_nvenc',True))
    calls=[]
    def run(command, **kwargs):
        encoder=command[command.index('-c:v')+1]; calls.append(encoder)
        if encoder=='h264_nvenc':
            kwargs['diagnostics'].append({'returncode':1,'stderr':'Cannot load nvcuda.dll','completed_seconds':0})
            return 1
        (kwargs['cwd']/'output.tmp.mp4').write_bytes(b'encoded')
        kwargs['diagnostics'].append({'returncode':0,'stderr':'','completed_seconds':1})
        return 0
    monkeypatch.setattr(burner, '_run_ffmpeg', run)
    result=burner.burn_subtitles(burner.BurnRequest(video,subs,out), storage_check=lambda _:None)
    assert calls==['h264_nvenc','libx264'] and result.encoder=='libx264'
    receipt=json.loads(result.diagnostic_path.read_text(encoding='utf-8'))
    assert receipt['actual_encoder']=='libx264'
    assert 'nvcuda.dll' in receipt['attempts'][0]['stderr']
    assert not any(path.name.startswith('.subtitle-burn-') for path in tmp_path.iterdir())


def test_late_gpu_error_does_not_repeat_whole_video_on_cpu(monkeypatch, tmp_path):
    video=tmp_path/'video.mp4'; video.write_bytes(b'video')
    subs=tmp_path/'subs.srt'; subs.write_text('1\n00:00:00,000 --> 00:00:01,000\n测试\n', encoding='utf-8')
    font=tmp_path/'font.ttf'; font.write_bytes(b'font')
    out=tmp_path/'out.mp4'; calls=[]
    monkeypatch.setattr(burner, 'check_burn_capability', lambda:
        burner.BurnCapability(True,None,None,'ffmpeg','ffprobe',burner.FontChoice('TestFont',font)))
    monkeypatch.setattr(burner, '_probe_video', lambda *a: (1280,720,2000.0))
    monkeypatch.setattr(burner, 'select_encoder', lambda *a, **kw: burner.EncoderChoice('h264_nvenc',True))
    def run(command, **kwargs):
        calls.append(command[command.index('-c:v')+1])
        kwargs['diagnostics'].append({'returncode':1,'stderr':'NVENC runtime failure','completed_seconds':1200})
        return 1
    monkeypatch.setattr(burner, '_run_ffmpeg', run)
    with pytest.raises(burner.BurnError) as caught:
        burner.burn_subtitles(burner.BurnRequest(video,subs,out), storage_check=lambda _:None)
    assert caught.value.error_code=='burn_failed' and calls==['h264_nvenc']
    assert caught.value.diagnostic_path.is_file() and not out.exists()

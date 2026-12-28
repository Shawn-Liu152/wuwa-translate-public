"""Exercise native media stalls via run_download without a network request."""
import io
import subprocess
import sys
import time
import pytest
from web import downloads


class Clock:
    def __init__(self):self.value=0
    def monotonic(self):self.value+=1;return self.value
    def sleep(self,seconds):self.value+=seconds


@pytest.mark.parametrize('stdout',['[download] Destination: fixture\n'*100,'',
    'SUBTITLE_PROGRESS 12.0% | unchanged\n'*40],ids=['repeated-status','eof-before-exit','unchanged-percent'])
def test_native_stall_stops_owned_child_even_with_repeated_logs_or_eof(tmp_path,monkeypatch,stdout):
    clock=Clock();stopped=[];processes=[];checks=[]
    class Process:
        returncode=None
        def __init__(self,command,**kwargs):
            self.stdout=io.StringIO(stdout);processes.append(self)
        def poll(self):return self.returncode
        def wait(self,timeout=None):
            assert self.returncode is not None, 'Living child reached unbounded wait'
            return self.returncode
    def stop(process):process.returncode=1;stopped.append(process)
    def guardian():
        checks.append(1)
        return len(checks)>=20  # Keep the old implementation's RED bounded.
    monkeypatch.setattr(downloads,'time',clock)
    monkeypatch.setattr(downloads,'MEDIA_NO_PROGRESS_SECONDS',3,raising=False)
    monkeypatch.setattr(downloads.subprocess,'Popen',Process)
    monkeypatch.setattr(downloads,'_stop_download_process_tree',stop)
    with pytest.raises(RuntimeError,match='视频下载长时间无进展'):
        downloads.run_download('https://www.youtube.com/watch?v=abcdefghijk',str(tmp_path),
            download_subtitles=False,download_thumbnail=False,cancel_check=guardian,
            storage_metadata={'id':'abcdefghijk','duration':120,'filesize':1000})
    assert stopped and all(p.returncode is not None and p.stdout.closed for p in processes)
    assert len(checks)<20


def test_growing_media_is_progress_after_stdout_has_closed(tmp_path,monkeypatch):
    clock=Clock()
    class Process:
        returncode=None
        def __init__(self,command,**kwargs):
            self.stdout=io.StringIO('');self.calls=0
        def poll(self):
            self.calls+=1
            (tmp_path/'abcdefghijk.mp4').write_bytes(b'x'*self.calls)
            if self.calls>=7:self.returncode=0
            return self.returncode
        def wait(self,timeout=None):return self.returncode
    monkeypatch.setattr(downloads,'time',clock)
    monkeypatch.setattr(downloads,'MEDIA_NO_PROGRESS_SECONDS',3)
    monkeypatch.setattr(downloads.subprocess,'Popen',Process)
    monkeypatch.setattr(downloads,'_stop_download_process_tree',lambda p:None)
    result=downloads.run_download('https://www.youtube.com/watch?v=abcdefghijk',str(tmp_path),
        download_subtitles=False,download_thumbnail=False,
        storage_metadata={'id':'abcdefghijk','duration':120,'filesize':1000})
    assert result['video'].endswith('abcdefghijk.mp4')
    assert (tmp_path/'abcdefghijk.mp4').stat().st_size>=7


def test_native_ffmpeg_download_receives_explicit_input_timeout(tmp_path,monkeypatch):
    commands=[]
    class Process:
        returncode=0
        def __init__(self,command,**kwargs):
            commands.append(command);self.stdout=io.StringIO('')
            (tmp_path/'abcdefghijk.mp4').write_bytes(b'fixture-media')
        def poll(self):return 0
        def wait(self,timeout=None):return 0
    monkeypatch.setattr(downloads.subprocess,'Popen',Process)
    downloads.run_download('https://www.youtube.com/watch?v=abcdefghijk',str(tmp_path),
        download_subtitles=False,download_thumbnail=False,
        storage_metadata={'id':'abcdefghijk','duration':120,'filesize':1000})
    assert len(commands)==1
    command=commands[0]
    assert '--downloader-args' in command
    value=command[command.index('--downloader-args')+1]
    assert value=='ffmpeg_i:-rw_timeout 30000000'
    from yt_dlp.options import parseOpts
    options=parseOpts(['--downloader-args',value,'https://www.youtube.com/watch?v=abcdefghijk'])[1]
    assert options.external_downloader_args['ffmpeg_i']==['-rw_timeout','30000000']


def test_unrelated_log_growth_is_not_media_progress(tmp_path,monkeypatch):
    clock=Clock();checks=[]
    class Process:
        returncode=None
        def __init__(self,command,**kwargs):self.stdout=io.StringIO('');self.calls=0
        def poll(self):
            self.calls+=1
            (tmp_path/'abcdefghijk.mp4.log').write_bytes(b'x'*self.calls)
            return self.returncode
        def wait(self,timeout=None):return self.returncode
    def stop(p):p.returncode=1
    def guardian():checks.append(1);return len(checks)>=20
    monkeypatch.setattr(downloads,'time',clock)
    monkeypatch.setattr(downloads,'MEDIA_NO_PROGRESS_SECONDS',3)
    monkeypatch.setattr(downloads.subprocess,'Popen',Process)
    monkeypatch.setattr(downloads,'_stop_download_process_tree',stop)
    with pytest.raises(RuntimeError,match='视频下载长时间无进展'):
        downloads.run_download('https://www.youtube.com/watch?v=abcdefghijk',str(tmp_path),
            download_subtitles=False,download_thumbnail=False,cancel_check=guardian,
            storage_metadata={'id':'abcdefghijk','duration':120,'filesize':1000})
    assert len(checks)<20


def test_stall_deadline_reaps_actual_owned_child(tmp_path,monkeypatch):
    actual_popen=subprocess.Popen;owned=[];began=time.monotonic()
    command=[sys.executable,'-I','-c',
        'import time; print("[download] Destination: synthetic",flush=True); time.sleep(60)']
    def tracked(args,**kwargs):
        process=actual_popen(args,**kwargs)
        if args[:len(command)]==command:owned.append(process)
        return process
    monkeypatch.setattr(downloads,'_download_module_command',lambda:list(command))
    monkeypatch.setattr(downloads.subprocess,'Popen',tracked)
    monkeypatch.setattr(downloads,'MEDIA_NO_PROGRESS_SECONDS',.15)
    try:
        with pytest.raises(RuntimeError,match='视频下载长时间无进展'):
            downloads.run_download('https://www.youtube.com/watch?v=abcdefghijk',str(tmp_path),
                download_subtitles=False,download_thumbnail=False,
                cancel_check=lambda:time.monotonic()-began>3,
                storage_metadata={'id':'abcdefghijk','duration':120,'filesize':1000})
        assert owned and all(p.poll() is not None for p in owned)
        assert time.monotonic()-began<6
    finally:
        for process in owned:
            if process.poll() is None:
                process.kill();process.wait(timeout=3)


@pytest.mark.parametrize('suffix', sorted(downloads._VIDEO_FILE_SUFFIXES | downloads._AUDIO_FILE_SUFFIXES))
def test_all_accepted_media_formats_extend_idle_deadline(tmp_path, monkeypatch, suffix):
    clock=Clock()
    monkeypatch.setattr(downloads,'time',clock)
    monkeypatch.setattr(downloads,'MEDIA_NO_PROGRESS_SECONDS',3)
    progress=downloads._MediaProgress(tmp_path,'abcdefghijk')
    media=tmp_path/f'abcdefghijk.f140{suffix}.part'
    for size in range(1,9):
        media.write_bytes(b'x'*size);progress.check()


def test_second_stream_and_merge_keep_progress_only_while_media_grows(tmp_path,monkeypatch):
    clock=Clock()
    monkeypatch.setattr(downloads,'time',clock)
    monkeypatch.setattr(downloads,'MEDIA_NO_PROGRESS_SECONDS',3)
    progress=downloads._MediaProgress(tmp_path,'abcdefghijk')
    progress.check('SUBTITLE_PROGRESS 100%')
    audio=tmp_path/'abcdefghijk.f140.m4a.part'
    for size in range(1,8):
        audio.write_bytes(b'a'*size);progress.check(f'SUBTITLE_PROGRESS {size}%')
    progress.check('frame= 1 size= 1 time=00:00:10.00')
    media=tmp_path/'abcdefghijk.temp.mp4'
    for size in range(1,8):
        media.write_bytes(b'v'*size);progress.check(f'frame= 1 size= 1 time=00:00:0{size}.00')
    with pytest.raises(RuntimeError,match='视频下载长时间无进展'):
        for _ in range(5):progress.check('SUBTITLE_PROGRESS 5%')

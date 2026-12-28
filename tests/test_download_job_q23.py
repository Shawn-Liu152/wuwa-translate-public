"""Windows ownership proof using only an isolated synthetic yt-dlp package."""
import ctypes
from ctypes import wintypes
import os
import subprocess
import sys
import time

import pytest

from web import downloads


def test_job_setup_failure_does_not_start_unowned_downloader(monkeypatch, capsys):
    from web import download_worker
    called = []
    def fail():
        raise OSError('SYNTHETIC PRIVATE DETAIL')
    monkeypatch.setattr(download_worker, '_own_process_tree', fail)
    monkeypatch.setattr(download_worker.runpy, 'run_module', lambda *a, **kw: called.append(a))
    assert download_worker.main() == 1
    assert not called
    error = capsys.readouterr().err
    assert '下载进程保护无法启动' in error
    assert 'PRIVATE' not in error


def test_job_setup_error_is_utf8_even_when_child_starts_with_gbk(tmp_path):
    from pathlib import Path
    script = tmp_path / 'synthetic-gbk-failure.py'
    worker = Path(downloads.__file__).with_name('download_worker.py')
    script.write_text(
        'import runpy, sys\n'
        'sys.stderr.reconfigure(encoding="gbk")\n'
        f'namespace = runpy.run_path({str(worker)!r})\n'
        'def fail(): raise OSError("SYNTHETIC PRIVATE DETAIL")\n'
        'main = namespace["main"]\n'
        'main.__globals__["_own_process_tree"] = fail\n'
        'raise SystemExit(main())\n', encoding='utf-8')
    result = subprocess.run([sys.executable, '-I', str(script)], cwd=tmp_path,
        env=downloads._download_child_env(), capture_output=True, timeout=10)
    assert result.returncode == 1
    assert result.stderr.decode('utf-8').splitlines() == ['ERROR: 下载进程保护无法启动；请重试，已完成的字幕保留']
    assert not result.stdout


@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object lifecycle')
@pytest.mark.parametrize('root_exits', [True, False], ids=['root-exits-first', 'cancel-live-root'])
def test_owned_descendant_exits_even_when_download_root_exits(tmp_path, monkeypatch, root_exits):
    deps = tmp_path / 'trusted'; package = deps / 'yt_dlp'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('', encoding='utf-8')
    pid_file, ack_file = tmp_path / 'child.pid', tmp_path / 'exit.ack'
    (package / '__main__.py').write_text(
        'import os, subprocess, sys, time\n'
        'from pathlib import Path\n'
        'child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])\n'
        f'Path({str(pid_file)!r}).write_text(str(child.pid))\n'
        'deadline = time.monotonic() + 8\n'
        f'while not Path({str(ack_file)!r}).exists() and time.monotonic() < deadline: time.sleep(.02)\n'
        'os._exit(0)\n', encoding='utf-8')
    monkeypatch.setattr(downloads, '_project_runtime_deps_dir', lambda: deps)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    process = subprocess.Popen(downloads._download_module_command(), cwd=tmp_path,
        env=downloads._download_child_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW)
    child_handle = None
    try:
        deadline = time.monotonic() + 5
        while not pid_file.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        assert pid_file.exists(), 'Synthetic child did not start'
        # Hold this exact process object before releasing its parent. No PID search.
        child_handle = kernel.OpenProcess(0x100000 | 0x0001, False, int(pid_file.read_text()))
        assert child_handle, ctypes.get_last_error()
        assert kernel.WaitForSingleObject(child_handle, 0) == 258
        if root_exits:
            ack_file.write_text('exit', encoding='utf-8')
            assert process.wait(timeout=3) == 0
        else:
            downloads._stop_download_process_tree(process)
            assert process.poll() is not None
        assert kernel.WaitForSingleObject(child_handle, 3000) == 0, 'Owned FFmpeg-like child leaked'
        # An inherited stdout pipe must reach EOF too.
        assert process.communicate(timeout=2)[0] == b''
    finally:
        if child_handle:
            if kernel.WaitForSingleObject(child_handle, 0) == 258:
                kernel.TerminateProcess(child_handle, 1)
                kernel.WaitForSingleObject(child_handle, 3000)
            kernel.CloseHandle(child_handle)
        if process.poll() is None:
            process.kill(); process.wait(timeout=3)
        process.stdout.close()

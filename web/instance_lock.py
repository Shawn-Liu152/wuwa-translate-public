"""OS-owned lifetime lock; no session secrets or PID files grant ownership."""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path


RESTART_GUIDANCE = (
    "工作台可能仍在运行，未打开新页面或启动第二个实例。请返回原页面；"
    "若刷新后会话失效，请先等待任务完成或暂停任务，再正常关闭启动器并重新启动。"
    "若仍无法启动，请确认所有本目录启动器均已退出，再检查 .runtime 中的实例状态文件。"
)


def is_link_or_reparse(path: Path) -> bool:
    """Support the documented Python 3.11 runtime (no Path.is_junction)."""
    if path.is_symlink():
        return True
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except FileNotFoundError:
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


@contextmanager
def instance_lock(path: Path):
    """Never unlink the lock: concurrent callers must lock the same inode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_link_or_reparse(path):
        raise SystemExit(RESTART_GUIDANCE)
    handle = path.open("a+b")
    locked = False
    try:
        # All processes lock byte zero, including an initially empty file.
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
        yield
    except OSError as error:
        if not locked:
            raise SystemExit(RESTART_GUIDANCE) from error
        raise
    finally:
        # Closing releases the OS lock, also on process termination.
        handle.close()


def process_is_alive(pid: int) -> bool | None:
    """False means positively absent; denied/uncertain identity fails closed."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return None
        return True
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return False if ctypes.get_last_error() == 87 else None
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return code.value == 259  # STILL_ACTIVE (conservative if exit code is 259)
    finally:
        kernel.CloseHandle(handle)

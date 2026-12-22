"""Win32 SMB exclusive file-handle commit lock for NAS v3 atomic manifest commits.

Lock validity is governed strictly by the OS exclusive handle (dwShareMode=0 on Windows, fcntl/flock
fallback on POSIX) — never by stale lock file existence or wall-clock timeouts.
"""
from __future__ import annotations

import ctypes
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator


if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CreateFileW = _kernel32.CreateFileW
    _CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    _CreateFileW.restype = ctypes.c_void_p
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [ctypes.c_void_p]
    _CloseHandle.restype = ctypes.c_int

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_ALWAYS = 4
    _FILE_ATTRIBUTE_NORMAL = 0x00000080
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _SHARING_VIOLATION = 32
    _LOCK_VIOLATION = 33


@contextmanager
def smb_commit_lock(
    lock_path: Path,
    timeout_s: float = 20.0,
    check_cancel: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Acquire an OS-level exclusive handle on `lock_path` for the brief manifest commit window."""
    if check_cancel is not None:
        check_cancel()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.5, timeout_s)

    if os.name == "nt":
        handle = None
        while True:
            if check_cancel is not None:
                check_cancel()
            h = _CreateFileW(
                str(lock_path),
                _GENERIC_READ | _GENERIC_WRITE,
                0,  # dwShareMode=0 -> strictly exclusive on NTFS and SMB
                None,
                _OPEN_ALWAYS,
                _FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if h != _INVALID_HANDLE_VALUE and h is not None:
                handle = h
                break
            err = ctypes.get_last_error()
            if err not in (_SHARING_VIOLATION, _LOCK_VIOLATION):
                raise OSError(err, f"无法获取 NAS 提交锁: {lock_path}")
            if time.monotonic() >= deadline:
                raise TimeoutError("另一台电脑正在提交 NAS 同步，请稍后重试")
            time.sleep(0.15)
        try:
            yield
        finally:
            if handle is not None:
                _CloseHandle(handle)
        return

    import fcntl

    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            if check_cancel is not None:
                check_cancel()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("另一台电脑正在提交 NAS 同步，请稍后重试")
                time.sleep(0.15)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)

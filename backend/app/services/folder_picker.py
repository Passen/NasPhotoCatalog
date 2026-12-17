"""In-process Windows folder picker. Called on a FastAPI worker, never the event loop."""
from __future__ import annotations

import ctypes as ct
import os
from pathlib import Path, PureWindowsPath
import subprocess
from threading import Lock
from uuid import UUID


_dialog_lock = Lock()
_last_local: str | None = None


class PickerBusy(Exception):
    pass


def reveal_in_explorer(target: Path) -> None:
    """Open Windows File Explorer to target's parent folder with target highlighted/selected."""
    if os.name != "nt":
        raise OSError("仅支持 Windows 文件资源管理器定位")
    norm = os.path.normpath(str(target))
    # Prefer Win32 SHOpenFolderAndSelectItems so commas, spaces, Unicode, and UNC paths (\\NAS\...) select reliably.
    try:
        from ctypes import byref, c_uint, c_void_p, c_wchar_p
        ole = ct.WinDLL("ole32")
        shell = ct.WinDLL("shell32")
        initialized = ole.CoInitializeEx(None, 0x2 | 0x4) >= 0
        pidl = c_void_p()
        try:
            shell.SHParseDisplayName.argtypes = [c_wchar_p, c_void_p, ct.POINTER(c_void_p), c_uint, ct.POINTER(c_uint)]
            shell.SHParseDisplayName.restype = ct.c_long
            shell.SHOpenFolderAndSelectItems.argtypes = [c_void_p, c_uint, c_void_p, c_uint]
            shell.SHOpenFolderAndSelectItems.restype = ct.c_long
            shell.ILFree.argtypes = [c_void_p]
            hr = shell.SHParseDisplayName(norm, None, byref(pidl), 0, None)
            if hr >= 0 and pidl.value:
                hr2 = shell.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                if hr2 >= 0:
                    return
        finally:
            if pidl.value:
                shell.ILFree(pidl)
            if initialized:
                ole.CoUninitialize()
    except Exception:
        pass
    subprocess.Popen(["explorer.exe", f"/select,{norm}"])


def choose_folder(title: str, initial: str = "") -> str:
    if not _dialog_lock.acquire(blocking=False):
        raise PickerBusy
    try:
        return _show_dialog(title, initial) if initial else _show_dialog(title)
    finally:
        _dialog_lock.release()


def _show_dialog(title: str, initial: str = "") -> str:
    if os.name != "nt":
        raise OSError("仅支持 Windows 文件夹选择器")

    from ctypes import byref, c_long, c_uint, c_void_p, c_wchar_p, wintypes

    def method(index, name, *args):
        # ctypes supplies the COM 'this' pointer. Slot numbers follow shobjidl_core.h.
        return ct.WINFUNCTYPE(c_long, *args)(index, name)

    def check(hr):
        if hr < 0:
            raise ct.WinError(hr)

    clsid = UUID("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7").bytes_le  # FileOpenDialog
    file_dialog = UUID("42F85136-DB7E-439C-85F1-E4075D135FC8").bytes_le
    shell_item = UUID("43826D1E-E718-42EE-BC55-A1E261C37BFE").bytes_le
    release = method(2, "Release")
    ole = ct.WinDLL("ole32")
    shell = ct.WinDLL("shell32")
    user = ct.WinDLL("user32")
    user.CreateWindowExW.restype = wintypes.HWND
    dialog, item, path = c_void_p(), c_void_p(), c_void_p()
    owner = None
    global _last_local

    # Each request can land on a different worker. Balance even an S_FALSE result.
    check(ole.CoInitializeEx(None, 0x2 | 0x4))  # STA, disable OLE 1.0 DDE
    try:
        check(ole.CoCreateInstance(clsid, None, 1, file_dialog, byref(dialog)))
        options = c_uint()
        check(method(10, "GetOptions", ct.POINTER(c_uint))(dialog, byref(options)))
        # PICKFOLDERS | FORCEFILESYSTEM | PATHMUSTEXIST | NOCHANGEDIR | DONTADDTORECENT
        flags = options.value | 0x20 | 0x40 | 0x800 | 0x8 | 0x02000000
        check(method(9, "SetOptions", c_uint)(dialog, flags))
        check(method(17, "SetTitle", c_wchar_p)(dialog, title))

        # Don't let the shell reopen a stale NAS folder before displaying the window.
        initial = initial or _last_local or os.environ.get("USERPROFILE", "")
        if initial:
            folder = c_void_p()
            if shell.SHCreateItemFromParsingName(initial, None, shell_item, byref(folder)) >= 0:
                try:
                    method(12, "SetFolder", c_void_p)(dialog, folder)
                finally:
                    release(folder)

        # A zero-size tool window provides an owner without a taskbar button.
        # Ask Windows for keyboard focus; topmost keeps the dialog visible if denied.
        owner = user.CreateWindowExW(0x88, "STATIC", "", 0x90000000, 0, 0, 0, 0, None, None, None, None)
        if owner:
            user.SetForegroundWindow(wintypes.HWND(owner))
        hr = method(3, "Show", wintypes.HWND)(dialog, owner)
        if hr & 0xFFFFFFFF == 0x800704C7:  # HRESULT_FROM_WIN32(ERROR_CANCELLED)
            return ""
        check(hr)
        check(method(20, "GetResult", ct.POINTER(c_void_p))(dialog, byref(item)))
        # SIGDN_FILESYSPATH returns a CoTaskMem-allocated, UTF-16 absolute path.
        check(method(5, "GetDisplayName", c_uint, ct.POINTER(c_void_p))(item, 0x80058000, byref(path)))
        result = ct.wstring_at(path)
        root = PureWindowsPath(result).anchor
        if root and not root.startswith("\\\\") and ct.windll.kernel32.GetDriveTypeW(root) == 3:
            _last_local = result
        return result
    finally:
        if path:
            ole.CoTaskMemFree(path)
        if item:
            release(item)
        if dialog:
            release(dialog)
        if owner:
            user.DestroyWindow(wintypes.HWND(owner))
        ole.CoUninitialize()

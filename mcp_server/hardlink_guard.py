"""Fail-closed physical-file alias checks for multiply linked readable files."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path

from path_guards import is_protected_secret_file


def windows_hardlink_names(path: Path) -> list[Path]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.FindFirstFileNameW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                      ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR]
    k32.FindFirstFileNameW.restype = wintypes.HANDLE
    k32.FindNextFileNameW.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR]
    k32.FindNextFileNameW.restype = wintypes.BOOL
    k32.FindClose.argtypes = [wintypes.HANDLE]
    k32.FindClose.restype = wintypes.BOOL
    buf = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(buf))
    handle = k32.FindFirstFileNameW(str(path), 0, ctypes.byref(size), buf)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        raise OSError("Hardlink enumeration failed")
    aliases = []
    try:
        while True:
            aliases.append(Path(path.anchor) / buf.value.lstrip("\\/"))
            size.value = len(buf)
            if not k32.FindNextFileNameW(handle, ctypes.byref(size), buf):
                if ctypes.get_last_error() != 38:  # ERROR_HANDLE_EOF
                    raise OSError("Hardlink enumeration incomplete")
                break
    finally:
        k32.FindClose(handle)
    return aliases


def assert_safe_hardlink_aliases(cfg, identity):
    if identity.nlink <= 1:
        return
    message = "Access denied (PROTECTED_HARDLINK_ALIAS): Cannot verify all file aliases are safe."
    # POSIX has no portable complete reverse-inode enumeration. Even a clean
    # data/ scan cannot prove other credential aliases do not exist elsewhere.
    if os.name != "nt":
        raise PermissionError(message)
    try:
        aliases = windows_hardlink_names(identity.final_path)
        if len(aliases) < identity.nlink:
            raise PermissionError(message)
        data = cfg.data_dir.resolve()
        for alias in aliases:
            final = alias.resolve()
            if final == data or final.is_relative_to(data) or is_protected_secret_file(final):
                raise PermissionError(message)
            # Enumeration itself is path-based: reject names replaced during it.
            # Python's Windows st_ino may use FILE_ID_128; do not compare it to
            # the guard's BY_HANDLE_FILE_INFORMATION 64-bit FileIndex.
            import fs_guard
            handle = fs_guard._open_win_no_reparse_handle(alias)
            try:
                opened, _ = fs_guard._query_win_handle_identity(handle)
                if (opened.volume_serial, opened.file_index) != (identity.volume_serial, identity.file_index):
                    raise PermissionError(message)
                actual = opened.final_path.resolve()
                if actual == data or actual.is_relative_to(data) or is_protected_secret_file(actual):
                    raise PermissionError(message)
            finally:
                fs_guard._K32.CloseHandle(handle)
    except (OSError, ValueError):
        raise PermissionError(message) from None

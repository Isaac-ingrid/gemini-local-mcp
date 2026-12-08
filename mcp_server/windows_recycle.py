"""Zero-dependency Windows Recycle Bin helper using Win32 SHFileOperationW.

Moves a single regular file to the Windows Recycle Bin with a same-directory
hardlink backup for atomic rollback if the operation fails or is aborted.
Never falls back to permanent deletion (unlink/rmtree).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import uuid
from pathlib import Path
from typing import Any

FO_DELETE = 0x0003
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400
FOF_WANTNUKEWARNING = 0x4000

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        _pack_ = 1
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", ctypes.c_void_p),
        ("pTo", ctypes.c_void_p),
        ("fFlags", wintypes.WORD),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", wintypes.LPVOID),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def is_symlink_or_reparse_point(path: Path) -> bool:
    """Return True if ``path`` is a symbolic link or Windows reparse point/junction."""
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return False


def _invoke_sh_file_operation_delete(abs_path: str) -> tuple[int, bool]:
    """Invoke Win32 shell32.SHFileOperationW to move ``abs_path`` to Recycle Bin."""
    shell32 = ctypes.windll.shell32
    shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
    shell32.SHFileOperationW.restype = ctypes.c_int

    # pFrom must be double-null-terminated. create_unicode_buffer(s + "\0")
    # appends one trailing null automatically, yielding two trailing nulls.
    from_buf = ctypes.create_unicode_buffer(abs_path + "\0")

    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = ctypes.addressof(from_buf)
    op.pTo = None
    op.fFlags = (
        FOF_ALLOWUNDO
        | FOF_NOCONFIRMATION
        | FOF_SILENT
        | FOF_NOERRORUI
        | FOF_WANTNUKEWARNING
    )
    op.fAnyOperationsAborted = False
    op.hNameMappings = None
    op.lpszProgressTitle = None

    rc = int(shell32.SHFileOperationW(ctypes.byref(op)))
    return rc, bool(op.fAnyOperationsAborted)


def move_file_to_recycle_bin(target: Path) -> dict[str, Any]:
    """Move a single regular file to the Windows Recycle Bin safely.

    Creates a same-directory hardlink backup prior to invoking ``SHFileOperationW``
    with ``FOF_ALLOWUNDO | FOF_WANTNUKEWARNING``. If the shell operation fails,
    aborts, or leaves the file in an unexpected state, the hardlink backup is
    restored to the original path and a ``RuntimeError`` is raised.
    """
    if os.name != "nt":
        raise RuntimeError("Windows Recycle Bin deletion is only supported on Windows.")

    if not os.path.lexists(target):
        raise FileNotFoundError(f"File does not exist: '{target}'")
    if is_symlink_or_reparse_point(target):
        raise PermissionError(f"Refusing to recycle symbolic link or reparse point: '{target}'")
    if target.is_dir() or not target.is_file():
        raise PermissionError(f"Only a single regular file can be recycled: '{target}'")

    abs_path = os.path.abspath(str(target))
    backup_path = target.parent / f".mcp-recycle-{uuid.uuid4().hex}"

    try:
        os.link(abs_path, str(backup_path))
    except OSError as exc:
        raise RuntimeError(
            f"Cannot create hardlink safety backup before recycling '{abs_path}': {exc}. "
            "Refusing to fall back to permanent deletion."
        ) from exc

    recycled_ok = False
    rc = -1
    aborted = True
    try:
        rc, aborted = _invoke_sh_file_operation_delete(abs_path)
        recycled_ok = (rc == 0) and (not aborted) and (not os.path.lexists(abs_path))
        if not recycled_ok:
            raise RuntimeError(
                f"Windows Recycle Bin operation did not succeed for '{abs_path}' "
                f"(rc={rc}, aborted={aborted}). Original file has been preserved."
            )
    except Exception:
        # Roll back: ensure the original file is restored from the hardlink backup.
        if backup_path.exists():
            if not os.path.lexists(abs_path):
                try:
                    os.replace(backup_path, abs_path)
                except OSError:
                    pass
            else:
                try:
                    backup_path.unlink()
                except OSError:
                    pass
        raise
    else:
        # Remove temporary hardlink backup only after Recycle Bin move succeeded.
        if backup_path.exists():
            try:
                backup_path.unlink()
            except OSError:
                pass

    return {
        "recycled": True,
        "path": abs_path,
        "method": "SHFileOperationW",
    }

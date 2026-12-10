"""Read-only conservative state-directory permission inspection (no shell/UI)."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat


def _windows_warnings(path: Path) -> list[str]:
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    adv.GetAce.restype = wintypes.BOOL
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p
    dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    rc = adv.GetNamedSecurityInfoW(str(path), 1, 4, None, None, ctypes.byref(dacl), None,
                                   ctypes.byref(descriptor))
    if rc:
        raise OSError("Cannot inspect data directory ACL")
    warnings = []
    try:
        if not dacl:
            return ["Null DACL grants unrestricted access."]
        # ACL header: BYTE revision, BYTE reserved, WORD size, WORD aceCount.
        count = ctypes.c_ushort.from_address(dacl.value + 4).value
        for idx in range(count):
            ace = ctypes.c_void_p()
            if not adv.GetAce(dacl, idx, ctypes.byref(ace)):
                raise OSError("Cannot inspect ACL entry")
            ace_type = ctypes.c_ubyte.from_address(ace.value).value
            if ace_type not in (0, 5, 9, 11):  # allow and callback/object allow
                continue
            mask = ctypes.c_uint32.from_address(ace.value + 4).value
            if not mask & (0x40000000 | 0x10000000 | 0xD0156):
                continue
            offset = 8
            if ace_type in (5, 11):
                flags = ctypes.c_uint32.from_address(ace.value + 8).value
                offset = 12 + (16 if flags & 1 else 0) + (16 if flags & 2 else 0)
            sid = wintypes.LPWSTR()
            if not adv.ConvertSidToStringSidW(ace.value + offset, ctypes.byref(sid)):
                raise OSError("Cannot inspect ACL trustee")
            try:
                if sid.value in ("S-1-1-0", "S-1-5-32-545"):
                    warnings.append(f"Broad group {sid.value} has write/control permission.")
            finally:
                k32.LocalFree(ctypes.cast(sid, ctypes.c_void_p))
    finally:
        k32.LocalFree(descriptor)
    return warnings


def check_data_permissions(path: Path) -> dict:
    try:
        if not path.is_dir():
            raise OSError("Data directory does not exist; permissions unverified.")
        if path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
            raise OSError("Data directory is a reparse point; permissions unverified.")
        warnings = (_windows_warnings(path) if os.name == "nt" else
                    (["Group/other permissions must be absent (mode & 0o077 != 0)."]
                     if stat.S_IMODE(path.stat().st_mode) & 0o077 else []))
        return {"permissions_checked": True, "permissions_ok": not warnings,
                "permission_warnings": warnings}
    except OSError as exc:
        return {"permissions_checked": False, "permissions_ok": False,
                "permission_warnings": [str(exc)]}

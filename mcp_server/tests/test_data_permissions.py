"""ACL/mode diagnostics change permissions only on pytest-owned temporary dirs."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from data_permissions import check_data_permissions


def set_test_acl(path, sddl):
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR,
        wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    adv.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    adv.SetFileSecurityW.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    # Retain the actual user SID, including when Administrators is deny-only in
    # a filtered UAC token. BA alone is insufficient for fixture cleanup.
    adv.GetUserNameW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    username, size = ctypes.create_unicode_buffer(256), wintypes.DWORD(256)
    assert adv.GetUserNameW(username, ctypes.byref(size))
    adv.LookupAccountNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
    sid_size, domain_size, use = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
    adv.LookupAccountNameW(None, username.value, None, ctypes.byref(sid_size), None,
                           ctypes.byref(domain_size), ctypes.byref(use))
    sid_bytes = ctypes.create_string_buffer(sid_size.value)
    domain = ctypes.create_unicode_buffer(domain_size.value)
    assert adv.LookupAccountNameW(None, username.value, sid_bytes, ctypes.byref(sid_size), domain,
                                  ctypes.byref(domain_size), ctypes.byref(use))
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    sid_string = wintypes.LPWSTR()
    assert adv.ConvertSidToStringSidW(sid_bytes, ctypes.byref(sid_string))
    try:
        sddl = sddl.replace("D:P", f"D:P(A;;FA;;;{sid_string.value})", 1)
    finally:
        k32.LocalFree(ctypes.cast(sid_string, ctypes.c_void_p))
    descriptor = ctypes.c_void_p()
    assert adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None)
    try:
        assert adv.SetFileSecurityW(str(path), 4 | 0x80000000, descriptor)
    finally:
        k32.LocalFree(descriptor)


@pytest.mark.parametrize("broad", ["WD", "BU"])
def test_windows_broad_write_acl_is_rejected(tmp_path, broad):
    if os.name != "nt":
        pytest.skip("Win32 DACL contract")
    target = tmp_path / "state"
    target.mkdir()
    set_test_acl(target, f"D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{broad})")
    result = check_data_permissions(target)
    assert result["permissions_checked"]
    assert not result["permissions_ok"]
    assert result["permission_warnings"]
    set_test_acl(target, "D:P(A;;FA;;;SY)(A;;FA;;;BA)")
    assert check_data_permissions(target)["permissions_ok"]


def test_posix_private_mode_and_missing_permissions(tmp_path):
    missing = check_data_permissions(tmp_path / "missing")
    assert not missing["permissions_checked"] and not missing["permissions_ok"]
    if os.name != "nt":
        tmp_path.chmod(0o700)
        assert check_data_permissions(tmp_path)["permissions_ok"]
        tmp_path.chmod(0o750)
        assert not check_data_permissions(tmp_path)["permissions_ok"]

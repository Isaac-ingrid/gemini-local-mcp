"""Unified filesystem guardrails, ancestor reparse checks, and handle-bound snapshots."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import os
import re
from pathlib import Path
from typing import NamedTuple

import windows_recycle
from config import WorkspaceConfig, get_active_dir, load_allowed_roots
from path_guards import is_protected_secret_file

_RESERVED_WIN_DEVICE_NAMES: frozenset[str] = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(1, 10)), "COM\u00b9", "COM\u00b2", "COM\u00b3",
    *(f"LPT{i}" for i in range(1, 10)), "LPT\u00b9", "LPT\u00b2", "LPT\u00b3",
})

_GENERIC_READ = 0x80000000
_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_ACCESS_DENIED = 5
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class FileIdentity(NamedTuple):
    """OS-level identity of an opened file handle."""

    volume_serial: int
    file_index: int
    size_bytes: int
    nlink: int
    final_path: Path


class VerifiedFileSnapshot(NamedTuple):
    """Raw bytes, SHA-256 digest, and handle identity read from one verified handle."""

    raw: bytes
    sha256: str
    identity: FileIdentity


if os.name == "nt":
    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FILETIME),
            ("ftLastAccessTime", _FILETIME),
            ("ftLastWriteTime", _FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    _K32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _K32.CreateFileW.restype = wintypes.HANDLE
    _K32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
    _K32.GetFileInformationByHandle.restype = wintypes.BOOL
    _K32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    _K32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _K32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    _K32.ReadFile.restype = wintypes.BOOL
    _K32.CloseHandle.argtypes = [wintypes.HANDLE]
    _K32.CloseHandle.restype = wintypes.BOOL
else:
    _K32 = None


def find_owning_root(path: Path, allowed_roots: dict[str, Path]) -> tuple[str, Path] | None:
    """Return the most specific allowlisted ``(alias, root_path)`` containing ``path``."""
    matches = [(alias, root) for alias, root in allowed_roots.items() if path == root or path.is_relative_to(root)]
    if not matches:
        return None
    matches.sort(key=lambda item: len(str(item[1])), reverse=True)
    return matches[0]


def validate_raw_path_syntax(path_str: str) -> str:
    """Reject null bytes, UNC/device namespaces, drive-relative paths, ADS streams, reserved names, and trailing dots/spaces."""
    if "\x00" in path_str:
        raise ValueError("Path contains null byte.")
    if not path_str or not path_str.strip():
        return "."

    cleaned = path_str.lstrip()
    if cleaned.startswith(("\\\\", "//")):
        raise PermissionError("Access denied (DEVICE_OR_UNC_BLOCKED): UNC and Win32 device paths are forbidden.")

    has_drive = len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":"
    if has_drive:
        if len(cleaned) < 3 or cleaned[2] not in ("/", "\\"):
            raise PermissionError(
                f"Access denied (DRIVE_RELATIVE_PATH_BLOCKED): Windows drive-relative path '{cleaned}' is forbidden."
            )
        rest = cleaned[3:]
    else:
        rest = cleaned

    if ":" in rest:
        raise PermissionError("Access denied (ADS_STREAM_BLOCKED): NTFS alternate data streams are forbidden.")

    for seg in re.split(r"[\\/]+", rest):
        if not seg or seg in (".", ".."):
            continue
        if seg.endswith(".") or seg.endswith(" "):
            raise PermissionError(
                f"Access denied (AMBIGUOUS_COMPONENT_BLOCKED): Path segment '{seg}' cannot end with a dot or space."
            )
        if seg.split(".", 1)[0].upper() in _RESERVED_WIN_DEVICE_NAMES:
            raise PermissionError(
                f"Access denied (RESERVED_DEVICE_BLOCKED): Reserved Windows device name '{seg}' is forbidden."
            )
    return cleaned


def ensure_strict_relative_path(path_str: str) -> str:
    """Validate syntax and require a strictly relative path (no drive letter, root slash, or absolute anchor)."""
    validated = validate_raw_path_syntax(path_str)
    p = Path(validated)
    if p.is_absolute() or bool(p.drive) or validated.startswith(("/", "\\")):
        raise PermissionError("REL_PATH_MUST_BE_RELATIVE: Path must be strictly relative to project_path.")
    return validated


def verify_no_reparse_ancestors(target: Path, boundary_root: Path) -> None:
    """Walk from ``boundary_root`` down to ``target`` and reject any symlink or NTFS reparse point."""
    root_abs = Path(os.path.abspath(str(boundary_root)))
    target_abs = Path(os.path.abspath(str(target)))
    if windows_recycle.is_symlink_or_reparse_point(root_abs):
        raise PermissionError("Access denied (REPARSE_POINT_BLOCKED): Boundary root is a symbolic link or reparse point.")
    if not (target_abs == root_abs or target_abs.is_relative_to(root_abs)):
        raise PermissionError("Access denied (PATH_ESCAPES_BOUNDARY): Path escapes boundary root.")

    cur = root_abs
    for part in target_abs.relative_to(root_abs).parts:
        cur = cur / part
        if os.path.lexists(cur) and windows_recycle.is_symlink_or_reparse_point(cur):
            raise PermissionError(
                f"Access denied (REPARSE_POINT_BLOCKED): Refusing to access symbolic link or reparse point '{part}'."
            )


def has_reparse_in_chain(target: Path, boundary_root: Path) -> bool:
    """Return True if ``target`` or any ancestor below ``boundary_root`` is a symlink/reparse point."""
    try:
        verify_no_reparse_ancestors(target, boundary_root)
        return False
    except PermissionError:
        return True


def resolve_guarded_path(
    cfg: WorkspaceConfig,
    path_str: str = ".",
    *,
    must_exist: bool = False,
    base_root: Path | None = None,
) -> Path:
    """Resolve ``path_str`` strictly within allowlisted roots (or locked ``base_root``) with ancestor reparse checks."""
    cleaned = validate_raw_path_syntax(path_str)
    allowed = load_allowed_roots(cfg)
    data_resolved = cfg.data_dir.resolve()

    if base_root is not None:
        anchor = base_root.resolve()
        if anchor == data_resolved or anchor.is_relative_to(data_resolved):
            raise PermissionError("Access denied: sensitive data directory is protected.")
        owner = find_owning_root(anchor, allowed)
        if owner is None:
            raise PermissionError("Access denied: base_root resolves outside allowlisted roots.")
        owning_root = owner[1]
        verify_no_reparse_ancestors(anchor, owning_root)
        boundary_root = anchor
        raw_path = Path(cleaned)
        unres = raw_path if raw_path.is_absolute() else (anchor / raw_path)
    else:
        if cleaned != ".":
            alias_key = cleaned[1:] if cleaned.startswith("@") else cleaned
            if alias_key in allowed:
                resolved_root = allowed[alias_key].resolve(strict=must_exist)
                if resolved_root == data_resolved or resolved_root.is_relative_to(data_resolved):
                    raise PermissionError("Access denied: sensitive data directory is protected.")
                verify_no_reparse_ancestors(resolved_root, resolved_root)
                return resolved_root

        raw_path = Path(cleaned)
        if raw_path.is_absolute():
            unres = raw_path
            abs_lex = Path(os.path.abspath(str(unres)))
            if abs_lex == data_resolved or abs_lex.is_relative_to(data_resolved):
                raise PermissionError("Access denied: sensitive data directory is protected.")
            owner = find_owning_root(abs_lex, allowed)
            if owner is None:
                raise PermissionError("Access denied (OUTSIDE_ALLOWED_ROOTS): Path is outside allowlisted roots.")
            owning_root = boundary_root = owner[1]
        else:
            anchor = get_active_dir(cfg)
            owner = find_owning_root(anchor, allowed)
            owning_root = boundary_root = owner[1] if owner else cfg.workspace_root.resolve()
            verify_no_reparse_ancestors(anchor, owning_root)
            unres = anchor / raw_path

    abs_lex = Path(os.path.abspath(str(unres)))
    if abs_lex == data_resolved or abs_lex.is_relative_to(data_resolved):
        raise PermissionError("Access denied: sensitive data directory is protected.")
    if not (abs_lex == boundary_root or abs_lex.is_relative_to(boundary_root)):
        raise PermissionError("Access denied (PATH_ESCAPES_BOUNDARY): Path escapes boundary root.")

    verify_no_reparse_ancestors(abs_lex, owning_root)

    resolved = abs_lex.resolve(strict=False)
    if resolved == data_resolved or resolved.is_relative_to(data_resolved):
        raise PermissionError("Access denied: sensitive data directory is protected.")
    if not (resolved == boundary_root or resolved.is_relative_to(boundary_root)):
        raise PermissionError("Access denied (PATH_ESCAPES_BOUNDARY): Path escapes boundary root.")

    if must_exist and not abs_lex.exists():
        raise FileNotFoundError("PATH_NOT_FOUND: Requested workspace path does not exist.")
    return abs_lex.resolve(strict=True) if must_exist else resolved


def _normalize_win_final_path(raw_final: str) -> Path:
    if raw_final.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + raw_final[8:])
    return Path(raw_final[4:]) if raw_final.startswith("\\\\?\\") else Path(raw_final)


def _query_win_handle_identity(handle: int) -> tuple[FileIdentity, int]:
    assert _K32 is not None
    info = _BY_HANDLE_FILE_INFORMATION()
    if not _K32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed")

    attrs = int(info.dwFileAttributes)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise PermissionError("Access denied (REPARSE_POINT_BLOCKED): Refusing to access symbolic link or reparse point.")
    if attrs & _FILE_ATTRIBUTE_DIRECTORY:
        raise IsADirectoryError("Target handle is a directory, not a regular file.")

    buf_len = 512
    buf = ctypes.create_unicode_buffer(buf_len)
    needed = int(_K32.GetFinalPathNameByHandleW(handle, buf, buf_len, 0))
    if needed >= buf_len:
        buf = ctypes.create_unicode_buffer(needed + 2)
        needed = int(_K32.GetFinalPathNameByHandleW(handle, buf, needed + 2, 0))
    if needed == 0:
        raise OSError(ctypes.get_last_error(), "GetFinalPathNameByHandleW failed")

    identity = FileIdentity(
        volume_serial=int(info.dwVolumeSerialNumber),
        file_index=(int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow),
        size_bytes=(int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow),
        nlink=int(info.nNumberOfLinks),
        final_path=_normalize_win_final_path(buf.value),
    )
    return identity, attrs


def _validate_handle_identity(
    cfg: WorkspaceConfig, identity: FileIdentity, *, boundary_root: Path, reject_hardlinks: bool
) -> None:
    data_resolved = cfg.data_dir.resolve()
    bound_resolved = boundary_root.resolve()
    final_res = identity.final_path.resolve(strict=False)
    if final_res == data_resolved or final_res.is_relative_to(data_resolved):
        raise PermissionError("Access denied: handle resolved inside protected data directory.")
    if not (final_res == bound_resolved or final_res.is_relative_to(bound_resolved)):
        raise PermissionError("Access denied: handle resolved outside authorized boundary root.")
    if is_protected_secret_file(final_res):
        raise PermissionError("Access denied: protected credential or private-key file.")
    if reject_hardlinks and identity.nlink > 1:
        raise PermissionError(
            f"Access denied (HARDLINK_TARGET_REJECTED): Refusing to modify file with multiple hardlinks (nlink={identity.nlink})."
        )
    if identity.nlink > 1:
        from hardlink_guard import assert_safe_hardlink_aliases
        assert_safe_hardlink_aliases(cfg, identity)


def _open_win_no_reparse_handle(target: Path) -> int:
    assert _K32 is not None
    handle = _K32.CreateFileW(
        str(target), _GENERIC_READ, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_ATTRIBUTE_NORMAL, None,
    )
    if handle is None or handle == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
            raise FileNotFoundError(f"File not found: '{target.name}'")
        if err == _ERROR_ACCESS_DENIED and target.exists() and target.is_dir():
            raise IsADirectoryError(f"Not a file: '{target.name}'")
        raise PermissionError(f"Access denied opening file (winerr={err}).")
    return handle


def _posix_stat_identity(fd: int, target: Path) -> FileIdentity:
    st = os.fstat(fd)
    return FileIdentity(int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_nlink), target.resolve())


def pin_parent_directory(cfg, target: Path, *, boundary_root: Path, create_parents=False):
    from fs_write_guard import pin_parent_directory as pin
    return pin(cfg, target, boundary_root=boundary_root, create_parents=create_parents)


def inspect_existing_file(
    cfg: WorkspaceConfig, target: Path, *, boundary_root: Path, reject_hardlinks: bool = False
) -> FileIdentity:
    """Open ``target`` without following reparse points and validate its kernel file identity."""
    verify_no_reparse_ancestors(target, boundary_root)
    if os.name == "nt":
        assert _K32 is not None
        handle = _open_win_no_reparse_handle(target)
        try:
            identity, _ = _query_win_handle_identity(handle)
        finally:
            _K32.CloseHandle(handle)
    else:
        fd = os.open(str(target), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            identity = _posix_stat_identity(fd, target)
        finally:
            os.close(fd)
    _validate_handle_identity(cfg, identity, boundary_root=boundary_root, reject_hardlinks=reject_hardlinks)
    return identity


def read_verified_file_snapshot(
    cfg: WorkspaceConfig, target: Path, *, boundary_root: Path, max_bytes: int, reject_hardlinks: bool = False
) -> VerifiedFileSnapshot:
    """Open ``target`` once without reparse traversal, verify identity, and read raw bytes + SHA-256."""
    verify_no_reparse_ancestors(target, boundary_root)
    if os.name == "nt":
        assert _K32 is not None
        handle = _open_win_no_reparse_handle(target)
        try:
            identity, _ = _query_win_handle_identity(handle)
            _validate_handle_identity(cfg, identity, boundary_root=boundary_root, reject_hardlinks=reject_hardlinks)
            if identity.size_bytes > max_bytes:
                raise ValueError(f"File exceeds maximum size limit ({max_bytes} bytes): {identity.size_bytes} bytes.")
            chunks: list[bytes] = []
            total = 0
            buf = ctypes.create_string_buffer(65536)
            bytes_read = wintypes.DWORD(0)
            while True:
                if not _K32.ReadFile(handle, buf, 65536, ctypes.byref(bytes_read), None):
                    raise OSError(ctypes.get_last_error(), "ReadFile failed")
                n = int(bytes_read.value)
                if n == 0:
                    break
                total += n
                if total > max_bytes:
                    raise ValueError(f"File grew past maximum size limit ({max_bytes} bytes) while reading.")
                chunks.append(buf.raw[:n])
            raw = b"".join(chunks)
        finally:
            _K32.CloseHandle(handle)
    else:
        fd = os.open(str(target), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            identity = _posix_stat_identity(fd, target)
            _validate_handle_identity(cfg, identity, boundary_root=boundary_root, reject_hardlinks=reject_hardlinks)
            if identity.size_bytes > max_bytes:
                raise ValueError(f"File exceeds maximum size limit ({max_bytes} bytes): {identity.size_bytes} bytes.")
            raw = os.read(fd, max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError(f"File exceeds maximum size limit ({max_bytes} bytes).")
        finally:
            os.close(fd)
    return VerifiedFileSnapshot(raw=raw, sha256=hashlib.sha256(raw).hexdigest(), identity=identity)

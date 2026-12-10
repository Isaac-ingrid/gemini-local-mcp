"""Pinned ancestor chains and directory-relative staging for workspace writes."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import secrets
import stat
from typing import Callable

import fs_guard


class PinnedParent:
    def __init__(self, parent: Path, fd: int | None):
        self.parent, self.fd = parent, fd

    def stage(self, raw: bytes, prefix: str):
        """Create, flush and clean a same-directory file through the pinned fd."""
        return self._stage(raw, prefix)

    @contextmanager
    def _stage(self, raw: bytes, prefix: str):
        name = prefix + secrets.token_hex(12)
        path = self.parent / name
        fd = os.open(name if self.fd is not None else path,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            yield path
        finally:
            try:
                os.unlink(name if self.fd is not None else path, dir_fd=self.fd)
            except FileNotFoundError:
                pass

    def replace(self, source: Path, target: Path, replace_fn: Callable = os.replace):
        if self.fd is None:
            replace_fn(source, target)
        else:
            replace_fn(source.name, target.name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)

    def discard_staged(self, name: str):
        """Remove only a journal-owned basename through this directory handle."""
        if not name.startswith(".mcp-commit-") or Path(name).name != name:
            raise ValueError("RECOVERY_REQUIRED: Invalid staged file reference.")
        try:
            os.unlink(name if self.fd is not None else self.parent / name, dir_fd=self.fd)
        except FileNotFoundError:
            pass


def _open_windows_directory(path: Path):
    k32 = fs_guard._K32
    handle = k32.CreateFileW(str(path), 0x80000000, 0x1 | 0x2, None, 3,
                            0x02000000 | 0x00200000, None)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        raise PermissionError("DIRECTORY_PIN_FAILED: Cannot lock directory ancestry.")
    return handle


def _validate_windows_directory(cfg, handle, path: Path, boundary: Path):
    k32 = fs_guard._K32
    info = fs_guard._BY_HANDLE_FILE_INFORMATION()
    if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise PermissionError("DIRECTORY_PIN_FAILED: Cannot inspect directory handle.")
    if info.dwFileAttributes & 0x400 or not info.dwFileAttributes & 0x10:
        raise PermissionError("REPARSE_POINT_BLOCKED: Invalid directory handle.")
    buf = ctypes.create_unicode_buffer(32768)
    n = k32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
    if not n or n >= len(buf):
        raise PermissionError("DIRECTORY_PIN_FAILED: Cannot resolve directory handle.")
    final = fs_guard._normalize_win_final_path(buf.value)
    if final != path:
        raise PermissionError("DIRECTORY_IDENTITY_MISMATCH: Directory moved while opening.")
    if path == boundary or path.is_relative_to(boundary):
        fs_guard._validate_handle_identity(cfg, fs_guard.FileIdentity(0, 0, 0, 1, final),
                                           boundary_root=boundary, reject_hardlinks=False)


@contextmanager
def pin_parent_directory(cfg, target: Path, *, boundary_root: Path, create_parents=False):
    """Pin *every* ancestor, not just the immediate parent.

    Windows denies FILE_SHARE_DELETE on the chain. POSIX opens each component
    relative to its already opened parent and stages/replaces via the final fd.
    """
    parent = Path(os.path.abspath(target.parent))
    boundary = Path(os.path.abspath(boundary_root))
    fs_guard.verify_no_reparse_ancestors(parent, boundary)
    chain = [*reversed(parent.parents), parent]
    handles = []
    try:
        if os.name == "nt":
            for path in chain:
                if create_parents and not os.path.lexists(path):
                    path.mkdir()
                handle = _open_windows_directory(path)
                handles.append(handle)
                _validate_windows_directory(cfg, handle, path, boundary)
            pinned = PinnedParent(parent, None)
        else:
            fd = None
            for path in chain:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                name = str(path) if fd is None else path.name
                if create_parents:
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                new_fd = os.open(name, flags, dir_fd=fd)
                handles.append(new_fd)
                fd = new_fd
            # Compare the traversed fd to the lexical parent after opening.
            st, live = os.fstat(fd), os.stat(parent, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != (live.st_dev, live.st_ino):
                raise PermissionError("DIRECTORY_IDENTITY_MISMATCH: Directory changed while opening.")
            pinned = PinnedParent(parent, fd)
        fs_guard.verify_no_reparse_ancestors(parent, boundary)
        yield pinned
    finally:
        for handle in reversed(handles):
            fs_guard._K32.CloseHandle(handle) if os.name == "nt" else os.close(handle)

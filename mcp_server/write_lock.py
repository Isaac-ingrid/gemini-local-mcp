"""Reentrant thread/process write coordination; lock files keep a stable inode."""
from __future__ import annotations

from contextlib import contextmanager
import os
import threading
import time

from config import WorkspaceConfig

_THREAD_LOCK = threading.RLock()
_LOCAL = threading.local()


@contextmanager
def workspace_write_lock(cfg: WorkspaceConfig, *, timeout: float = 30.):
    """Serialize all workspace writers and plan updates sharing the state home."""
    key = str(cfg.data_dir.resolve())
    with _THREAD_LOCK:
        held = getattr(_LOCAL, "held", set())
        if key in held:
            yield
            return
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(cfg.data_dir / "workspace-write.lock", os.O_RDWR | os.O_CREAT, 0o600)
        locked = False
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            deadline = time.monotonic() + timeout
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("WORKSPACE_WRITE_LOCK_TIMEOUT") from None
                    time.sleep(.02)
            _LOCAL.held = held | {key}
            yield
        finally:
            _LOCAL.held = held
            if locked:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

"""Zero-disk-write SQLite queries, including committed WAL pages.

SQLite mode=ro may create/update -shm/-wal. Copy a stable DB/WAL pair into
memory instead. WAL format 3007000: verify header, salts and rolling checksum;
only complete committed transactions are applied. SQLite itself then parses
the reconstructed database with query_only enabled. Never ignore a live WAL.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
import struct

MAX_SNAPSHOT_BYTES = 128 * 1024 * 1024


def _read(path: Path) -> bytes:
    with path.open("rb") as fh:
        raw = fh.read(MAX_SNAPSHOT_BYTES + 1)
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise ValueError("READ_ONLY_DB_TOO_LARGE: State snapshot exceeds memory limit.")
    return raw


def _checksum(raw, endian, initial=(0, 0)):
    words = struct.unpack(endian + str(len(raw) // 4) + "I", raw)
    a, b = initial
    for i in range(0, len(words), 2):
        a = (a + words[i] + b) & 0xffffffff
        b = (b + words[i + 1] + a) & 0xffffffff
    return a, b


def _merge_wal(main: bytes, wal: bytes) -> bytes:
    if len(main) < 100 or main[:16] != b"SQLite format 3\0":
        raise ValueError("READ_ONLY_DB_INVALID: Invalid state database.")
    result = bytearray(main)
    if wal:
        if len(wal) < 32:
            raise ValueError("READ_ONLY_DB_BUSY: Incomplete WAL header; retry.")
        magic, version, page_size = struct.unpack(">III", wal[:12])
        if magic not in (0x377f0682, 0x377f0683) or version != 3007000:
            raise ValueError("READ_ONLY_DB_INVALID: Unsupported WAL format.")
        if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
            raise ValueError("READ_ONLY_DB_INVALID: Invalid WAL page size.")
        main_page_size = int.from_bytes(main[16:18], "big")
        if page_size != (65536 if main_page_size == 1 else main_page_size):
            raise ValueError("READ_ONLY_DB_INVALID: Database and WAL page sizes disagree.")
        endian = "<" if magic == 0x377f0682 else ">"
        checksum = _checksum(wal[:24], endian)
        if checksum != struct.unpack(">II", wal[24:32]):
            raise ValueError("READ_ONLY_DB_BUSY: Incomplete WAL header; retry.")
        pending = {}
        stride = 24 + page_size
        for offset in range(32, len(wal) - stride + 1, stride):
            frame, page = wal[offset:offset + 24], wal[offset + 24:offset + stride]
            if frame[8:16] != wal[16:24]:
                break  # stale frames following a WAL reset
            next_sum = _checksum(frame[:8] + page, endian, checksum)
            if next_sum != struct.unpack(">II", frame[16:24]):
                break  # torn/uncommitted tail; SQLite ignores it as well
            checksum = next_sum
            number, committed_pages = struct.unpack(">II", frame[:8])
            if not number or number * page_size > MAX_SNAPSHOT_BYTES:
                raise ValueError("READ_ONLY_DB_INVALID: Invalid WAL page number.")
            pending[number] = page
            if committed_pages:
                size = committed_pages * page_size
                if size > MAX_SNAPSHOT_BYTES:
                    raise ValueError("READ_ONLY_DB_TOO_LARGE: WAL commit exceeds memory limit.")
                if len(result) < size:
                    result.extend(b"\0" * (size - len(result)))
                for idx, content in pending.items():
                    if idx <= committed_pages:
                        result[(idx - 1) * page_size:idx * page_size] = content
                del result[size:]
                pending.clear()
    # An in-memory image has no WAL. Its page contents already include commits.
    result[18:20] = b"\x01\x01"
    return bytes(result)


@contextmanager
def readonly_connection(path: Path):
    wal_path = Path(str(path) + "-wal")
    journal = Path(str(path) + "-journal")
    if journal.exists() and journal.stat().st_size:
        raise ValueError("READ_ONLY_DB_BUSY: Rollback recovery requires a writable owner connection.")
    for _ in range(3):
        try:
            before = _read(path)
            wal = _read(wal_path) if wal_path.exists() else b""
            after = _read(path)
            wal_after = _read(wal_path) if wal_path.exists() else b""
        except FileNotFoundError:
            continue
        if before == after and wal == wal_after:
            break
    else:
        raise ValueError("READ_ONLY_DB_BUSY: State changed during snapshot; retry.")
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(_merge_wal(before, wal))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()

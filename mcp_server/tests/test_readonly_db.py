"""Real SQLite WAL anchors for zero-write reads; not a SQLite refinement proof."""
from pathlib import Path
import sqlite3

import pytest

from readonly_db import readonly_connection, _merge_wal


def test_wal_commit_boundaries_torn_tail_and_checksum(tmp_path):
    path = tmp_path / "state.db"
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE t(x)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        main = path.read_bytes()
        writer.execute("INSERT INTO t VALUES(1)")
        writer.commit()
        first = Path(str(path) + "-wal").read_bytes()
        writer.execute("INSERT INTO t VALUES(2)")
        writer.commit()
        both = Path(str(path) + "-wal").read_bytes()

        def rows(wal):
            conn = sqlite3.connect(":memory:")
            try:
                conn.deserialize(_merge_wal(main, wal))
                return conn.execute("SELECT x FROM t ORDER BY x").fetchall()
            finally:
                conn.close()
        assert rows(first) == [(1,)]
        assert rows(both) == [(1,), (2,)]
        assert rows(both + b"torn frame") == [(1,), (2,)]
        corrupted = bytearray(both)
        corrupted[-1] ^= 1
        assert rows(bytes(corrupted)) == [(1,)]
        header = bytearray(both)
        header[24] ^= 1
        with pytest.raises(ValueError, match="READ_ONLY_DB_BUSY"):
            rows(bytes(header))
        before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
        with readonly_connection(path) as reader:
            assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 2
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    finally:
        writer.close()

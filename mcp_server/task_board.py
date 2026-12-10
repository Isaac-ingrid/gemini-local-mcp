"""Persistent SQLite Task Board, execution run ledger, and artifact archiver."""

from __future__ import annotations

import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from config import WorkspaceConfig, assert_mutating_profile_allowed
from workspace_fs import resolve_workspace_path, to_relative_posix

TASK_STATUSES = frozenset({"pending", "in_progress", "completed", "failed", "cancelled"})
STEP_STATUSES = frozenset({"pending", "in_progress", "done", "failed", "skipped"})
PRIORITIES = frozenset({"low", "normal", "high"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    status TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    workspace_dir TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_index INTEGER NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, step_index)
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    command TEXT NOT NULL,
    shell TEXT NOT NULL,
    cwd TEXT NOT NULL,
    pid INTEGER,
    status TEXT NOT NULL,
    exit_code INTEGER,
    log_path TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    mode TEXT NOT NULL,
    payload TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    trigger_spec TEXT NOT NULL,
    script_path TEXT NOT NULL,
    windows_task_name TEXT NOT NULL,
    registered_in_windows INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_run_at TEXT
);
"""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect_db(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open a configured SQLite connection with WAL mode and foreign keys."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(cfg: WorkspaceConfig) -> None:
    """Initialize SQLite schema if not already present."""
    with connect_db(cfg.db_path) as conn:
        conn.executescript(SCHEMA_SQL)


@contextmanager
def connect_db_readonly(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Query a committed in-memory image without creating SQLite sidecars."""
    from readonly_db import readonly_connection
    with readonly_connection(db_path) as conn:
        yield conn


def _new_id(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    suffix = uuid.uuid4().hex[:6]
    return f"{prefix}-{stamp}-{suffix}"


def _derive_task_status(step_statuses: list[str]) -> str:
    if not step_statuses:
        return "pending"
    if any(s == "in_progress" for s in step_statuses):
        return "in_progress"
    if any(s == "failed" for s in step_statuses):
        return "failed"
    if all(s in ("done", "skipped") for s in step_statuses):
        return "completed"
    if any(s in ("done", "skipped") for s in step_statuses):
        return "in_progress"
    return "pending"


def create_task(
    cfg: WorkspaceConfig,
    *,
    title: str,
    goal: str,
    steps: list[str] | None = None,
    priority: str = "normal",
) -> dict[str, Any]:
    """Create a persistent task with optional ordered checklist steps."""
    assert_mutating_profile_allowed(cfg, "task_create")
    if not title.strip():
        raise ValueError("title must not be empty.")
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {sorted(PRIORITIES)}.")

    init_db(cfg)
    task_id = _new_id("task")
    now = utc_now_iso()

    task_dir = cfg.tasks_dir / task_id
    runs_dir = task_dir / "runs"
    art_dir = cfg.artifacts_dir / task_id
    runs_dir.mkdir(parents=True, exist_ok=True)
    art_dir.mkdir(parents=True, exist_ok=True)
    rel_task_dir = to_relative_posix(cfg, task_dir)

    cleaned_steps = [s.strip() for s in (steps or []) if s and s.strip()]

    with connect_db(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, goal, status, priority, workspace_dir, summary, created_at, updated_at)
            VALUES (?, ?, ?, 'pending', ?, ?, '', ?, ?)
            """,
            (task_id, title.strip(), goal.strip(), priority, rel_task_dir, now, now),
        )
        for idx, step_title in enumerate(cleaned_steps, start=1):
            conn.execute(
                """
                INSERT INTO task_steps (task_id, step_index, title, status, note, updated_at)
                VALUES (?, ?, ?, 'pending', '', ?)
                """,
                (task_id, idx, step_title, now),
            )

    return get_task(cfg, task_id)


def list_tasks(
    cfg: WorkspaceConfig,
    *,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List tasks with progress counts."""
    if not cfg.db_path.is_file():
        return {"count": 0, "tasks": []}
    if status is not None and status not in TASK_STATUSES:
        raise ValueError(f"status must be one of {sorted(TASK_STATUSES)}.")

    with connect_db_readonly(cfg.db_path) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()

        tasks: list[dict[str, Any]] = []
        for row in rows:
            counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status IN ('done', 'skipped') THEN 1 ELSE 0 END) AS finished
                FROM task_steps WHERE task_id = ?
                """,
                (row["id"],),
            ).fetchone()
            item = dict(row)
            item["total_steps"] = counts["total"] or 0
            item["finished_steps"] = counts["finished"] or 0
            tasks.append(item)

    return {"count": len(tasks), "tasks": tasks}


def get_task(cfg: WorkspaceConfig, task_id: str) -> dict[str, Any]:
    """Retrieve a task along with its steps, recent runs, and archived artifacts."""
    if not cfg.db_path.is_file():
        raise KeyError(f"Task not found: '{task_id}'.")
    with connect_db_readonly(cfg.db_path) as conn:
        task_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task_row:
            raise KeyError(f"Task not found: '{task_id}'.")

        steps = [
            dict(r)
            for r in conn.execute(
                "SELECT step_index, title, status, note, updated_at FROM task_steps WHERE task_id = ? ORDER BY step_index ASC",
                (task_id,),
            ).fetchall()
        ]
        runs = [
            dict(r)
            for r in conn.execute(
                "SELECT id, command, shell, cwd, pid, status, exit_code, log_path, started_at, finished_at FROM runs WHERE task_id = ? ORDER BY started_at DESC LIMIT 20",
                (task_id,),
            ).fetchall()
        ]
        artifacts = [
            dict(r)
            for r in conn.execute(
                "SELECT id, title, relative_path, description, size_bytes, created_at FROM artifacts WHERE task_id = ? ORDER BY created_at DESC",
                (task_id,),
            ).fetchall()
        ]

    result = dict(task_row)
    result["steps"] = steps
    result["runs"] = runs
    result["artifacts"] = artifacts
    return result


def update_step(
    cfg: WorkspaceConfig,
    *,
    task_id: str,
    step_index: int,
    status: str,
    note: str = "",
) -> dict[str, Any]:
    """Update a checklist step's status and auto-sync the parent task status."""
    assert_mutating_profile_allowed(cfg, "task_update_step")
    if status not in STEP_STATUSES:
        raise ValueError(f"step status must be one of {sorted(STEP_STATUSES)}.")

    init_db(cfg)
    now = utc_now_iso()
    with connect_db(cfg.db_path) as conn:
        task_row = conn.execute("SELECT id, status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task_row:
            raise KeyError(f"Task not found: '{task_id}'.")

        cur = conn.execute(
            """
            UPDATE task_steps
            SET status = ?, note = ?, updated_at = ?
            WHERE task_id = ? AND step_index = ?
            """,
            (status, note, now, task_id, step_index),
        )
        if cur.rowcount == 0:
            raise KeyError(f"Step {step_index} not found on task '{task_id}'.")

        step_rows = conn.execute(
            "SELECT status FROM task_steps WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        derived = _derive_task_status([r["status"] for r in step_rows])
        if task_row["status"] != "cancelled":
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (derived, now, task_id),
            )

    return get_task(cfg, task_id)


def update_task_status(
    cfg: WorkspaceConfig,
    *,
    task_id: str,
    status: str,
    summary: str | None = None,
) -> dict[str, Any]:
    """Explicitly update a task's status and optional summary."""
    assert_mutating_profile_allowed(cfg, "task_update_status")
    if status not in TASK_STATUSES:
        raise ValueError(f"status must be one of {sorted(TASK_STATUSES)}.")

    init_db(cfg)
    now = utc_now_iso()
    with connect_db(cfg.db_path) as conn:
        if summary is None:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, task_id),
            )
        else:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, summary = ?, updated_at = ? WHERE id = ?",
                (status, summary, now, task_id),
            )
        if cur.rowcount == 0:
            raise KeyError(f"Task not found: '{task_id}'.")

    return get_task(cfg, task_id)


def archive_artifact(
    cfg: WorkspaceConfig,
    *,
    task_id: str,
    source_path: str,
    title: str = "",
    description: str = "",
) -> dict[str, Any]:
    """Archive a workspace file into ``workspace/artifacts/<task_id>/`` and record it."""
    assert_mutating_profile_allowed(cfg, "task_archive_artifact")
    init_db(cfg)
    with connect_db(cfg.db_path) as conn:
        task_row = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task_row:
            raise KeyError(f"Task not found: '{task_id}'.")

    src = resolve_workspace_path(cfg, source_path, must_exist=True)
    if not src.is_file():
        raise IsADirectoryError(f"Artifact source must be a file: '{to_relative_posix(cfg, src)}'")

    dest_dir = (cfg.artifacts_dir / task_id).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    if src.parent == dest_dir:
        dest = src
    else:
        dest = dest_dir / src.name
        if dest.exists():
            stem, suffix = src.stem, src.suffix
            dest = dest_dir / f"{stem}-{uuid.uuid4().hex[:4]}{suffix}"
        shutil.copy2(src, dest)

    artifact_id = _new_id("art")
    rel_dest = to_relative_posix(cfg, dest)
    size_bytes = dest.stat().st_size
    now = utc_now_iso()
    effective_title = title.strip() or dest.name

    with connect_db(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO artifacts (id, task_id, title, relative_path, description, size_bytes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (artifact_id, task_id, effective_title, rel_dest, description.strip(), size_bytes, now),
        )
        conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id))

    return {
        "id": artifact_id,
        "task_id": task_id,
        "title": effective_title,
        "relative_path": rel_dest,
        "description": description.strip(),
        "size_bytes": size_bytes,
        "created_at": now,
    }

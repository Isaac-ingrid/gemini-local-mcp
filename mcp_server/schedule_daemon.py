"""Lightweight local background scheduler daemon for Gemini Task Workspace.

Runs at standard user privilege (no UAC elevation required), polling SQLite
``schedules`` and executing due ``workspace/schedules/<id>.ps1`` jobs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from config import ensure_layout, get_effective_exec_profile, load_config
from task_board import connect_db, init_db, utc_now_iso
from workspace_fs import resolve_workspace_path

WEEKDAY_MAP = {
    0: "MON",
    1: "TUE",
    2: "WED",
    3: "THU",
    4: "FRI",
    5: "SAT",
    6: "SUN",
}


def is_schedule_due(row: dict, now_local: datetime) -> bool:
    """Determine whether an enabled local-daemon schedule should fire at ``now_local``."""
    if not row.get("enabled") or row.get("registered_in_windows"):
        return False

    trigger_type = row["trigger_type"]
    spec = row["trigger_spec"].strip()
    last_run_raw = row.get("last_run_at")
    last_local: datetime | None = None
    if last_run_raw:
        try:
            last_local = datetime.fromisoformat(last_run_raw).astimezone()
        except ValueError:
            last_local = None

    current_hhmm = now_local.strftime("%H:%M")

    if trigger_type == "once":
        if last_local is not None:
            return False
        return current_hhmm == spec

    if trigger_type == "daily":
        if current_hhmm != spec:
            return False
        return last_local is None or last_local.date() != now_local.date()

    if trigger_type == "weekly":
        parts = spec.split(maxsplit=1)
        if len(parts) != 2:
            return False
        days = {d.strip().upper() for d in parts[0].split(",")}
        target_hhmm = parts[1].strip()
        today_tag = WEEKDAY_MAP[now_local.weekday()]
        if today_tag not in days or current_hhmm != target_hhmm:
            return False
        return last_local is None or last_local.date() != now_local.date()

    if trigger_type == "interval_minutes":
        try:
            minutes = int(spec)
        except ValueError:
            return False
        if minutes < 1:
            return False
        if last_local is None:
            try:
                created_local = datetime.fromisoformat(row["created_at"]).astimezone()
                return now_local >= created_local + timedelta(minutes=minutes)
            except ValueError:
                return False
        return now_local >= last_local + timedelta(minutes=minutes)

    return False


def _run_script(script_path: Path, cwd: Path) -> int:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
        ],
        cwd=str(cwd),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation_flags,
    )
    return proc.returncode


def run_once_tick(cfg) -> list[str]:
    """Check all schedules once and execute any due local jobs."""
    if get_effective_exec_profile(cfg) == "read_only":
        return []
    now_local = datetime.now().astimezone()
    fired: list[str] = []
    with connect_db(cfg.db_path) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM schedules WHERE enabled = 1").fetchall()]

    for row in rows:
        if not is_schedule_due(row, now_local):
            continue
        script_path = resolve_workspace_path(cfg, row["script_path"], must_exist=False)
        if not script_path.exists():
            continue
        now_utc = utc_now_iso()
        with connect_db(cfg.db_path) as conn:
            if row["trigger_type"] == "once":
                conn.execute(
                    "UPDATE schedules SET last_run_at = ?, enabled = 0 WHERE id = ?",
                    (now_utc, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE schedules SET last_run_at = ? WHERE id = ?",
                    (now_utc, row["id"]),
                )
        _run_script(script_path, cfg.workspace_root)
        fired.append(row["id"])
    return fired


def main() -> int:
    cfg = ensure_layout(load_config())
    init_db(cfg)
    pid_file = cfg.data_dir / "scheduler_daemon.pid"
    pid_file.write_text(
        json.dumps({"pid": os.getpid(), "started_at": utc_now_iso()}),
        encoding="utf-8",
    )
    log_file = cfg.schedules_dir / "daemon.log"
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(f"[{utc_now_iso()}] Scheduler daemon started (pid={os.getpid()}).\n")

    try:
        while True:
            try:
                fired = run_once_tick(cfg)
                if fired:
                    with log_file.open("a", encoding="utf-8") as fh:
                        fh.write(f"[{utc_now_iso()}] Triggered schedules: {', '.join(fired)}\n")
            except Exception as exc:
                with log_file.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{utc_now_iso()}] Tick error: {exc}\n")
            time.sleep(15)
    finally:
        if pid_file.exists():
            try:
                data = json.loads(pid_file.read_text(encoding="utf-8"))
                if data.get("pid") == os.getpid():
                    pid_file.unlink(missing_ok=True)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())

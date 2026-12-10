"""Detached background execution wrapper for Gemini Task Workspace."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

from command_runner import WindowsJobObject, build_safe_subprocess_env, spawn_process_in_job
from config import load_config
from task_board import connect_db, utc_now_iso


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute a command and record completion in SQLite.")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--log-file", required=True)
    parser.add_argument("--timeout", type=int, default=0)
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    cmd = args.cmd
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        return 2

    cfg = load_config()
    log_path = Path(args.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    safe_env = build_safe_subprocess_env()
    job = WindowsJobObject()

    exit_code: int | None = None
    status = "completed"
    try:
        with log_path.open("a", encoding="utf-8", errors="replace") as log_fh:
            proc = spawn_process_in_job(
                cmd,
                job=job,
                cwd=args.cwd,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                creationflags=creation_flags,
                env=safe_env,
            )
            timeout = args.timeout if args.timeout > 0 else None
            try:
                exit_code = proc.wait(timeout=timeout)
                status = "completed" if exit_code == 0 else "failed"
            except subprocess.TimeoutExpired:
                status = "timed_out"
                # Persist timed_out before terminating child so polling get_run_status
                # does not race and misclassify the exited child as 'failed'.
                with connect_db(cfg.db_path) as conn:
                    conn.execute(
                        "UPDATE runs SET status = 'timed_out' WHERE id = ? AND status = 'running'",
                        (args.run_id,),
                    )
                if job.active:
                    job.terminate(1)
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=creation_flags,
                    )
                else:
                    proc.kill()
                try:
                    exit_code = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    exit_code = None
                log_fh.write(f"\n[gemini-task-workspace] Run timed out after {timeout}s.\n")
    except Exception as exc:
        status = "failed"
        with log_path.open("a", encoding="utf-8", errors="replace") as log_fh:
            log_fh.write(f"\n[gemini-task-workspace] Execution error: {exc}\n")
    finally:
        job.close()

    with connect_db(cfg.db_path) as conn:
        row = conn.execute("SELECT status FROM runs WHERE id = ?", (args.run_id,)).fetchone()
        final_status = row["status"] if row and row["status"] == "cancelled" else status
        conn.execute(
            "UPDATE runs SET status = ?, exit_code = ?, finished_at = ? WHERE id = ?",
            (final_status, exit_code, utc_now_iso(), args.run_id),
        )
    return exit_code if isinstance(exit_code, int) else 1


if __name__ == "__main__":
    raise SystemExit(main())

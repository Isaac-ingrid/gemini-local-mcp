"""Windows Task Scheduler + local daemon scheduler and native desktop notifications."""

from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from command_runner import _is_pid_alive, run_hidden_cli, start_or_run, validate_command
from config import WorkspaceConfig, assert_mutating_profile_allowed
from task_board import connect_db, init_db, utc_now_iso
from workspace_fs import resolve_workspace_path, to_relative_posix

VALID_MODES = frozenset({"command", "gemini_prompt"})
VALID_TRIGGERS = frozenset({"once", "daily", "weekly", "interval_minutes"})
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
WEEKLY_PATTERN = re.compile(
    r"^(MON|TUE|WED|THU|FRI|SAT|SUN)(?:,(MON|TUE|WED|THU|FRI|SAT|SUN))*\s+((?:[01]\d|2[0-3]):[0-5]\d)$",
    re.IGNORECASE,
)


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_schtasks_args(
    windows_task_name: str,
    script_path: Path,
    trigger_type: str,
    trigger_spec: str,
) -> list[str]:
    ps_action = (
        f'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{script_path}"'
    )
    base = ["schtasks.exe", "/Create", "/F", "/TN", windows_task_name, "/TR", ps_action]

    if trigger_type == "once":
        if not TIME_PATTERN.match(trigger_spec):
            raise ValueError("trigger_spec for 'once' must be 'HH:MM' (24-hour format).")
        return [*base, "/SC", "ONCE", "/ST", trigger_spec]

    if trigger_type == "daily":
        if not TIME_PATTERN.match(trigger_spec):
            raise ValueError("trigger_spec for 'daily' must be 'HH:MM' (24-hour format).")
        return [*base, "/SC", "DAILY", "/ST", trigger_spec]

    if trigger_type == "weekly":
        match = WEEKLY_PATTERN.match(trigger_spec.strip())
        if not match:
            raise ValueError(
                "trigger_spec for 'weekly' must look like 'MON 09:00' or 'MON,FRI 18:30'."
            )
        days_part, time_part = trigger_spec.strip().split(maxsplit=1)
        return [*base, "/SC", "WEEKLY", "/D", days_part.upper(), "/ST", time_part]

    if trigger_type == "interval_minutes":
        try:
            minutes = int(trigger_spec)
        except ValueError as exc:
            raise ValueError("trigger_spec for 'interval_minutes' must be an integer (1..1439).") from exc
        if minutes < 1 or minutes > 1439:
            raise ValueError("interval_minutes must be between 1 and 1439.")
        return [*base, "/SC", "MINUTE", "/MO", str(minutes)]

    raise ValueError(f"Unsupported trigger_type '{trigger_type}'.")


def _write_schedule_script(
    cfg: WorkspaceConfig,
    schedule_id: str,
    name: str,
    mode: str,
    payload: str,
) -> Path:
    script_path = (cfg.schedules_dir / f"{schedule_id}.ps1").resolve()
    log_path = (cfg.schedules_dir / f"{schedule_id}.log").resolve()

    lines = [
        "$ErrorActionPreference = 'Continue'",
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
        "$OutputEncoding = [System.Text.Encoding]::UTF8",
        f"Set-Location -LiteralPath {_ps_single_quote(str(cfg.workspace_root))}",
        f"$logFile = {_ps_single_quote(str(log_path))}",
        f"Add-Content -Path $logFile -Value ('=== [' + (Get-Date -Format 's') + '] Triggered schedule {name} ({mode}) ===') -Encoding UTF8",
    ]

    if mode == "command":
        validate_command(payload, "powershell")
        lines.extend(
            [
                "& {",
                f"  {payload}",
                "} *>&1 | ForEach-Object {",
                "  $line = $_.ToString()",
                "  Add-Content -Path $logFile -Value $line -Encoding UTF8",
                "  Write-Output $line",
                "}",
            ]
        )
    else:
        gemini_bin = shutil.which("gemini") or "gemini"
        lines.extend(
            [
                f"Set-Location -LiteralPath {_ps_single_quote(str(cfg.repo_root))}",
                f"& {_ps_single_quote(gemini_bin)} -p {_ps_single_quote(payload)} --approval-mode auto_edit --output-format text *>&1 | ForEach-Object {{",
                "  $line = $_.ToString()",
                "  Add-Content -Path $logFile -Value $line -Encoding UTF8",
                "  Write-Output $line",
                "}",
            ]
        )

    lines.append(
        "$code = if ($null -eq $LASTEXITCODE) { if ($?) { 0 } else { 1 } } else { $LASTEXITCODE }"
    )
    lines.append(
        "Add-Content -Path $logFile -Value ('=== [' + (Get-Date -Format 's') + '] ExitCode: ' + $code + ' ===') -Encoding UTF8"
    )
    script_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return script_path


def create_scheduled_task(
    cfg: WorkspaceConfig,
    *,
    name: str,
    mode: str,
    payload: str,
    trigger_type: str,
    trigger_spec: str,
    task_id: str | None = None,
    register_windows_scheduler: bool = True,
) -> dict[str, Any]:
    """Create a scheduled task script, registering in Windows Task Scheduler or falling back to local daemon."""
    assert_mutating_profile_allowed(cfg, "schedule_create")
    if not NAME_PATTERN.match(name):
        raise ValueError("name must match ^[A-Za-z0-9_-]{1,48}$.")
    if mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {sorted(VALID_MODES)}.")
    if trigger_type not in VALID_TRIGGERS:
        raise ValueError(f"trigger_type must be one of {sorted(VALID_TRIGGERS)}.")
    if not payload or not payload.strip():
        raise ValueError("payload must not be empty.")

    init_db(cfg)
    if task_id:
        with connect_db(cfg.db_path) as conn:
            if not conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone():
                raise KeyError(f"Task not found: '{task_id}'.")

    schedule_id = f"sched-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"
    windows_task_name = f"GeminiTaskWorkspace\\{name}"
    script_path = _write_schedule_script(cfg, schedule_id, name, mode, payload.strip())
    schtasks_args = _build_schtasks_args(windows_task_name, script_path, trigger_type, trigger_spec.strip())

    registered = False
    schtasks_output = ""
    backend = "local_daemon"
    if register_windows_scheduler and os.name == "nt":
        rc, out_txt, err_txt = run_hidden_cli(schtasks_args)
        schtasks_output = (out_txt + "\n" + err_txt).strip()
        if rc == 0:
            registered = True
            backend = "windows_task_scheduler"
        else:
            backend = "local_daemon"

    rel_script = to_relative_posix(cfg, script_path)
    now = utc_now_iso()
    with connect_db(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO schedules (
                id, name, task_id, mode, payload, trigger_type, trigger_spec,
                script_path, windows_task_name, registered_in_windows, enabled, created_at, last_run_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL)
            """,
            (
                schedule_id,
                name,
                task_id,
                mode,
                payload.strip(),
                trigger_type,
                trigger_spec.strip(),
                rel_script,
                windows_task_name,
                1 if registered else 0,
                now,
            ),
        )

    daemon_info: dict[str, Any] | None = None
    if backend == "local_daemon":
        daemon_info = control_scheduler_daemon(cfg, "start")

    return {
        "id": schedule_id,
        "name": name,
        "task_id": task_id,
        "mode": mode,
        "trigger_type": trigger_type,
        "trigger_spec": trigger_spec.strip(),
        "script_path": rel_script,
        "windows_task_name": windows_task_name,
        "registered_in_windows": registered,
        "scheduler_backend": backend,
        "scheduler_message": schtasks_output,
        "local_daemon": daemon_info,
        "elevated_schtasks_command": subprocess.list2cmdline(schtasks_args),
        "created_at": now,
    }


def _query_windows_task_state(windows_task_name: str) -> dict[str, str] | None:
    if os.name != "nt":
        return None
    rc, out_txt, _ = run_hidden_cli(
        ["schtasks.exe", "/Query", "/TN", windows_task_name, "/FO", "CSV", "/NH"]
    )
    if rc != 0 or not out_txt.strip():
        return None
    reader = csv.reader(io.StringIO(out_txt.strip()))
    row = next(reader, None)
    if not row or len(row) < 3:
        return None
    return {
        "task_name": row[0],
        "next_run_time": row[1],
        "windows_status": row[2],
    }


def list_scheduled_tasks(cfg: WorkspaceConfig) -> dict[str, Any]:
    """List workspace schedules along with Windows Task Scheduler and local daemon state."""
    init_db(cfg)
    with connect_db(cfg.db_path) as conn:
        rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM schedules ORDER BY created_at DESC").fetchall()
        ]
    for item in rows:
        item["registered_in_windows"] = bool(item["registered_in_windows"])
        item["enabled"] = bool(item["enabled"])
        item["backend"] = "windows_task_scheduler" if item["registered_in_windows"] else "local_daemon"
        if item["registered_in_windows"]:
            item["windows_state"] = _query_windows_task_state(item["windows_task_name"])
        else:
            item["windows_state"] = None
    return {
        "count": len(rows),
        "daemon": control_scheduler_daemon(cfg, "status"),
        "schedules": rows,
    }


def run_schedule_now(
    cfg: WorkspaceConfig,
    schedule_id_or_name: str,
    *,
    background: bool = False,
) -> dict[str, Any]:
    """Execute a saved scheduled job immediately and record it in the runs ledger."""
    assert_mutating_profile_allowed(cfg, "schedule_run_now")
    init_db(cfg)
    with connect_db(cfg.db_path) as conn:
        row = conn.execute(
            "SELECT * FROM schedules WHERE id = ? OR name = ?",
            (schedule_id_or_name, schedule_id_or_name),
        ).fetchone()
        if not row:
            raise KeyError(f"Schedule not found: '{schedule_id_or_name}'.")
        item = dict(row)

    script_path = resolve_workspace_path(cfg, item["script_path"], must_exist=True)
    result = start_or_run(
        cfg,
        command=f"& {_ps_single_quote(str(script_path))}",
        shell="powershell",
        cwd=".",
        task_id=item.get("task_id"),
        background=background,
        timeout_sec=120,
    )
    with connect_db(cfg.db_path) as conn:
        conn.execute(
            "UPDATE schedules SET last_run_at = ? WHERE id = ?",
            (utc_now_iso(), item["id"]),
        )
    result["schedule_id"] = item["id"]
    result["schedule_name"] = item["name"]
    return result


def delete_scheduled_task(cfg: WorkspaceConfig, schedule_id_or_name: str) -> dict[str, Any]:
    """Delete a scheduled task from SQLite, its script file, and Windows Task Scheduler."""
    assert_mutating_profile_allowed(cfg, "schedule_delete")
    init_db(cfg)
    with connect_db(cfg.db_path) as conn:
        row = conn.execute(
            "SELECT * FROM schedules WHERE id = ? OR name = ?",
            (schedule_id_or_name, schedule_id_or_name),
        ).fetchone()
        if not row:
            raise KeyError(f"Schedule not found: '{schedule_id_or_name}'.")
        item = dict(row)

    windows_deleted = False
    if item["registered_in_windows"] and os.name == "nt":
        rc, _, _ = run_hidden_cli(
            ["schtasks.exe", "/Delete", "/F", "/TN", item["windows_task_name"]]
        )
        windows_deleted = rc == 0

    try:
        script_path = resolve_workspace_path(cfg, item["script_path"], must_exist=False)
        script_path.unlink(missing_ok=True)
    except Exception:
        pass

    with connect_db(cfg.db_path) as conn:
        conn.execute("DELETE FROM schedules WHERE id = ?", (item["id"],))

    return {
        "deleted_id": item["id"],
        "name": item["name"],
        "windows_task_name": item["windows_task_name"],
        "windows_deleted": windows_deleted,
    }


def control_scheduler_daemon(cfg: WorkspaceConfig, action: str = "status") -> dict[str, Any]:
    """Check, start, or stop the unprivileged local background scheduler daemon."""
    if action not in ("status", "start", "stop"):
        raise ValueError("action must be 'status', 'start', or 'stop'.")

    pid_file = cfg.data_dir / "scheduler_daemon.pid"
    current_pid: int | None = None
    started_at: str | None = None
    if pid_file.exists():
        try:
            meta = json.loads(pid_file.read_text(encoding="utf-8"))
            pid_val = meta.get("pid")
            if isinstance(pid_val, int) and _is_pid_alive(pid_val):
                current_pid = pid_val
                started_at = meta.get("started_at")
            else:
                pid_file.unlink(missing_ok=True)
        except Exception:
            pid_file.unlink(missing_ok=True)

    if action == "status":
        return {"running": current_pid is not None, "pid": current_pid, "started_at": started_at}

    assert_mutating_profile_allowed(cfg, f"schedule_daemon:{action}")
    if action == "stop":
        stopped = False
        if current_pid is not None:
            if os.name == "nt":
                rc, _, _ = run_hidden_cli(["taskkill", "/PID", str(current_pid), "/T", "/F"])
                stopped = rc == 0
            else:
                os.kill(current_pid, 9)
                stopped = True
            pid_file.unlink(missing_ok=True)
        return {"running": False, "stopped_pid": current_pid if stopped else None}

    # action == "start"
    if current_pid is not None:
        return {"running": True, "pid": current_pid, "started_at": started_at, "already_running": True}

    daemon_script = Path(__file__).with_name("schedule_daemon.py")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        # Avoid combining DETACHED_PROCESS with CREATE_NO_WINDOW (pops blank Windows Terminal).
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    env = os.environ.copy()
    env["GEMINI_TASK_REPO_ROOT"] = str(cfg.repo_root)
    env["GEMINI_TASK_WORKSPACE_ROOT"] = str(cfg.workspace_root)
    env["GEMINI_TASK_DATA_DIR"] = str(cfg.data_dir)
    proc = subprocess.Popen(
        [sys.executable, str(daemon_script)],
        cwd=str(cfg.workspace_root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        env=env,
        close_fds=True,
    )
    now = utc_now_iso()
    pid_file.write_text(json.dumps({"pid": proc.pid, "started_at": now}), encoding="utf-8")
    return {"running": True, "pid": proc.pid, "started_at": now, "already_running": False}


def send_windows_notification(title: str, message: str) -> dict[str, Any]:
    """Display a Windows desktop notification (WinRT Toast with Balloon fallback)."""
    if os.name != "nt":
        return {"sent": False, "method": "unsupported", "reason": "Non-Windows OS"}

    safe_title = html.escape((title or "Gemini Task Workspace").strip()[:120])
    safe_message = html.escape((message or "").strip()[:300])

    ps_script = f"""
$ErrorActionPreference = 'Stop'
$titleText = {_ps_single_quote(safe_title)}
$bodyText = {_ps_single_quote(safe_message)}
try {{
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml("<toast><visual><binding template='ToastText02'><text id='1'>$titleText</text><text id='2'>$bodyText</text></binding></visual></toast>")
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    $appId = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe'
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
    Write-Output 'toast'
}} catch {{
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $notify = New-Object System.Windows.Forms.NotifyIcon
    $notify.Icon = [System.Drawing.SystemIcons]::Information
    $notify.Visible = $true
    $notify.ShowBalloonTip(4000, $titleText, $bodyText, [System.Windows.Forms.ToolTipIcon]::Info)
    Start-Sleep -Milliseconds 600
    $notify.Dispose()
    Write-Output 'balloon'
}}
"""
    rc, out_txt, err_txt = run_hidden_cli(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        timeout=10,
    )
    if rc == 0:
        return {"sent": True, "method": out_txt.strip() or "toast"}
    return {"sent": False, "method": "failed", "error": (err_txt or out_txt).strip()}

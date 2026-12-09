"""Controlled workspace command runner with foreground & background support."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import WorkspaceConfig
from task_board import connect_db, init_db, utc_now_iso
from workspace_fs import decode_bytes, resolve_workspace_path, to_relative_posix

SUPPORTED_SHELLS = frozenset({"powershell", "python", "cmd"})

SAFE_SUBPROCESS_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PATH",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PSMODULEPATH",
        "HOMEDRIVE",
        "HOMEPATH",
        "NUMBER_OF_PROCESSORS",
    }
)

BLOCKED_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bformat(?:\.com)?\s+[a-z]:", re.IGNORECASE), "disk formatting is blocked"),
    (re.compile(r"\bdiskpart\b", re.IGNORECASE), "diskpart is blocked"),
    (re.compile(r"\bbcdedit\b", re.IGNORECASE), "bcdedit is blocked"),
    (re.compile(r"\bvssadmin\s+delete\b", re.IGNORECASE), "vssadmin delete is blocked"),
    (re.compile(r"\b(?:stop-computer|restart-computer)\b", re.IGNORECASE), "system shutdown/reboot is blocked"),
    (re.compile(r"\bshutdown(?:\.exe)?\s+/[srtp]", re.IGNORECASE), "system shutdown/reboot is blocked"),
    (re.compile(r"\breg\s+delete\s+hk(?:lm|cr|u)\b", re.IGNORECASE), "destructive registry deletion is blocked"),
    (re.compile(r"\bcipher\s+/w", re.IGNORECASE), "disk wipe command is blocked"),
    (
        re.compile(
            r"(?:remove-item|del|erase|rd|rmdir)\b[^\n]*(?:[a-z]:\\windows|[a-z]:\\program files|^[a-z]:\\$|['\"][a-z]:\\['\"])",
            re.IGNORECASE,
        ),
        "destructive root/system deletion is blocked",
    ),
    # P1-1: dynamic execution and encoded bypasses
    (re.compile(r"\biex\b", re.IGNORECASE), "dynamic PowerShell execution (iex) is blocked"),
    (re.compile(r"\binvoke-expression\b", re.IGNORECASE), "Invoke-Expression is blocked"),
    (re.compile(r"\binvoke-command\b", re.IGNORECASE), "Invoke-Command is blocked"),
    (
        re.compile(r"(?<!\w)-(?:enc|encodedcommand)\b|\bencodedcommand\b", re.IGNORECASE),
        "EncodedCommand bypass is blocked",
    ),
    # P1-1: system permissions, registry GUI, scheduler & LOLBins
    (re.compile(r"\bicacls(?:\.exe)?\b", re.IGNORECASE), "icacls is blocked"),
    (re.compile(r"\bcacls(?:\.exe)?\b", re.IGNORECASE), "cacls is blocked"),
    (re.compile(r"\btakeown(?:\.exe)?\b", re.IGNORECASE), "takeown is blocked"),
    (re.compile(r"\bregedit(?:\.exe)?\b", re.IGNORECASE), "regedit is blocked"),
    (re.compile(r"\bschtasks(?:\.exe)?\b", re.IGNORECASE), "schtasks is blocked"),
    (re.compile(r"\bsc\.exe\b", re.IGNORECASE), "sc.exe is blocked"),
    (re.compile(r"\brundll32(?:\.exe)?\b", re.IGNORECASE), "rundll32 is blocked"),
    (re.compile(r"\bregsvr32(?:\.exe)?\b", re.IGNORECASE), "regsvr32 is blocked"),
    (re.compile(r"\bmshta(?:\.exe)?\b", re.IGNORECASE), "mshta is blocked"),
    (re.compile(r"\bwscript(?:\.exe)?\b", re.IGNORECASE), "wscript is blocked"),
    (re.compile(r"\bcscript(?:\.exe)?\b", re.IGNORECASE), "cscript is blocked"),
    # P1-1: sensitive data/ file references
    (
        re.compile(
            r"\b(?:owner_credentials\.json|cf_tunnel_token\.txt|oauth\.db|allowed_roots\.json|active_dir\.json|skill_sources\.json)\b",
            re.IGNORECASE,
        ),
        "access to protected workspace data/ files is blocked",
    ),
)

_JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class WindowsJobObject:
    """Pure-ctypes Win32 Job Object configured with KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if os.name != "nt":
            return
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.LPVOID,
                wintypes.DWORD,
            ]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFO,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                k32.CloseHandle(handle)
                return
            self._handle = int(handle)
        except Exception:
            self._handle = None

    @property
    def active(self) -> bool:
        return self._handle is not None

    def assign_pid(self, pid: int) -> bool:
        if os.name != "nt" or not self._handle or pid <= 0:
            return False
        try:
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            hproc = k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
            if not hproc:
                return False
            try:
                return bool(k32.AssignProcessToJobObject(self._handle, hproc))
            finally:
                k32.CloseHandle(hproc)
        except Exception:
            return False

    def terminate(self, exit_code: int = 1) -> bool:
        if os.name != "nt" or not self._handle:
            return False
        try:
            k32 = ctypes.windll.kernel32
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            return bool(k32.TerminateJobObject(self._handle, exit_code))
        except Exception:
            return False

    def close(self) -> None:
        if os.name != "nt" or not self._handle:
            return
        handle = self._handle
        self._handle = None
        try:
            k32 = ctypes.windll.kernel32
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.CloseHandle(handle)
        except Exception:
            pass


def build_safe_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal allowlisted environment for child command execution."""
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        if key.upper() in SAFE_SUBPROCESS_ENV_KEYS:
            env[key] = val
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def validate_command(command: str, shell: str) -> None:
    """Validate shell choice and block catastrophic system-level commands."""
    if shell not in SUPPORTED_SHELLS:
        raise ValueError(f"Unsupported shell '{shell}'. Choose from {sorted(SUPPORTED_SHELLS)}.")
    if not command or not command.strip():
        raise ValueError("command must not be empty.")
    for pattern, reason in BLOCKED_PATTERNS:
        if pattern.search(command):
            raise PermissionError(f"Blocked command ({reason}).")


def _build_argv(command: str, shell: str) -> list[str]:
    if shell == "powershell":
        wrapped = (
            "[Console]::InputEncoding=[System.Text.Encoding]::UTF8; "
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "$OutputEncoding=[System.Text.Encoding]::UTF8; "
            f"{command}"
        )
        return [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            wrapped,
        ]
    if shell == "python":
        return [sys.executable, "-X", "utf8", "-c", command]
    return ["cmd.exe", "/d", "/c", command]


def _is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            ok = k32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok and exit_code.value == STILL_ACTIVE)
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_log_tail(log_path: Path, tail_lines: int = 80, max_chars: int = 12000) -> str:
    if not log_path.exists():
        return ""
    raw = log_path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    sliced = "\n".join(lines[-tail_lines:]) if tail_lines > 0 else text
    if len(sliced) > max_chars:
        return sliced[-max_chars:]
    return sliced


def _kill_process_tree(pid: int, job: WindowsJobObject | None = None) -> None:
    if job is not None and job.active:
        job.terminate(1)
    if os.name == "nt":
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def start_or_run(
    cfg: WorkspaceConfig,
    *,
    command: str,
    shell: str = "powershell",
    cwd: str = ".",
    task_id: str | None = None,
    background: bool = False,
    timeout_sec: int = 60,
    auto_background_sec: int = 0,
) -> dict[str, Any]:
    """Run a command inside the workspace either synchronously or in the background.

    When ``background=False`` and ``auto_background_sec > 0`` (used in remote
    Streamable HTTP mode to avoid client HTTP timeouts / Gemini 1185), the
    command runs via ``run_worker.py`` and waits up to ``auto_background_sec``
    seconds; if it finishes in time, the completed result is returned inline,
    otherwise it detaches cleanly as a running background task with ``run_id``.
    """
    validate_command(command, shell)
    init_db(cfg)

    resolved_cwd = resolve_workspace_path(cfg, cwd, must_exist=True)
    if not resolved_cwd.is_dir():
        raise NotADirectoryError(f"cwd must be a directory: '{to_relative_posix(cfg, resolved_cwd)}'")

    if task_id:
        with connect_db(cfg.db_path) as conn:
            row = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"Task not found: '{task_id}'.")
        runs_dir = cfg.tasks_dir / task_id / "runs"
    else:
        runs_dir = cfg.tasks_dir / "_ad_hoc" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    run_id = f"run-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"
    log_path = (runs_dir / f"{run_id}.log").resolve()
    rel_log = to_relative_posix(cfg, log_path)
    rel_cwd = to_relative_posix(cfg, resolved_cwd)
    argv = _build_argv(command, shell)
    started_at = utc_now_iso()

    with connect_db(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO runs (id, task_id, command, shell, cwd, pid, status, exit_code, log_path, started_at, finished_at)
            VALUES (?, ?, ?, ?, ?, NULL, 'running', NULL, ?, ?, NULL)
            """,
            (run_id, task_id, command, shell, rel_cwd, rel_log, started_at),
        )

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    use_worker = background or (auto_background_sec > 0)
    if use_worker:
        worker_script = Path(__file__).with_name("run_worker.py")
        worker_cmd = [
            sys.executable,
            str(worker_script),
            "--run-id",
            run_id,
            "--cwd",
            str(resolved_cwd),
            "--log-file",
            str(log_path),
            "--timeout",
            str(max(0, timeout_sec)),
            "--",
            *argv,
        ]
        bg_flags = creation_flags
        if os.name == "nt":
            # Never combine DETACHED_PROCESS with CREATE_NO_WINDOW: on Windows 11
            # with Windows Terminal, that combination pops a visible blank console window.
            bg_flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        worker_env = build_safe_subprocess_env(
            {
                "GEMINI_TASK_REPO_ROOT": str(cfg.repo_root),
                "GEMINI_TASK_WORKSPACE_ROOT": str(cfg.workspace_root),
                "GEMINI_TASK_DATA_DIR": str(cfg.data_dir),
            }
        )
        worker_proc = subprocess.Popen(
            worker_cmd,
            cwd=str(resolved_cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=bg_flags,
            env=worker_env,
            close_fds=True,
        )
        with connect_db(cfg.db_path) as conn:
            conn.execute("UPDATE runs SET pid = ? WHERE id = ?", (worker_proc.pid, run_id))

        if background:
            return {
                "run_id": run_id,
                "task_id": task_id,
                "status": "running",
                "background": True,
                "pid": worker_proc.pid,
                "cwd": rel_cwd,
                "log_path": rel_log,
                "started_at": started_at,
            }

        try:
            worker_proc.wait(timeout=max(1, auto_background_sec))
            completed = get_run_status(cfg, run_id)
            completed["background"] = False
            completed["auto_backgrounded"] = False
            return completed
        except subprocess.TimeoutExpired:
            partial_tail = _read_log_tail(log_path, tail_lines=40, max_chars=4000)
            return {
                "run_id": run_id,
                "task_id": task_id,
                "status": "running",
                "background": True,
                "auto_backgrounded": True,
                "pid": worker_proc.pid,
                "cwd": rel_cwd,
                "log_path": rel_log,
                "started_at": started_at,
                "output_tail": partial_tail,
                "hint": (
                    f"Command exceeded {auto_background_sec}s remote sync limit and continues "
                    "in the background to prevent client timeout; call run_status(run_id) to inspect progress."
                ),
            }

    effective_timeout = max(1, min(timeout_sec, 300))
    status = "completed"
    exit_code: int | None = None
    safe_env = build_safe_subprocess_env()
    job = WindowsJobObject()
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log_fh:
            proc = subprocess.Popen(
                argv,
                cwd=str(resolved_cwd),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                creationflags=creation_flags,
                env=safe_env,
            )
            job.assign_pid(proc.pid)
            try:
                exit_code = proc.wait(timeout=effective_timeout)
                status = "completed" if exit_code == 0 else "failed"
            except subprocess.TimeoutExpired:
                status = "timed_out"
                _kill_process_tree(proc.pid, job=job)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                log_fh.write(f"\n[gemini-task-workspace] Run timed out after {effective_timeout}s.\n")
    finally:
        job.close()

    finished_at = utc_now_iso()
    with connect_db(cfg.db_path) as conn:
        conn.execute(
            "UPDATE runs SET status = ?, exit_code = ?, finished_at = ? WHERE id = ?",
            (status, exit_code, finished_at, run_id),
        )

    return {
        "run_id": run_id,
        "task_id": task_id,
        "status": status,
        "background": False,
        "exit_code": exit_code,
        "cwd": rel_cwd,
        "log_path": rel_log,
        "started_at": started_at,
        "finished_at": finished_at,
        "output_tail": _read_log_tail(log_path, tail_lines=120),
    }


def get_run_status(
    cfg: WorkspaceConfig,
    run_id: str,
    *,
    tail_lines: int = 80,
) -> dict[str, Any]:
    """Query status and trailing log output for a foreground or background run."""
    init_db(cfg)
    with connect_db(cfg.db_path) as conn:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            raise KeyError(f"Run not found: '{run_id}'.")
        data = dict(row)

        if data["status"] == "running" and data["pid"] and not _is_pid_alive(data["pid"]):
            fresh = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if fresh and fresh["status"] != "running":
                data = dict(fresh)
            else:
                data["status"] = "failed"
                data["finished_at"] = utc_now_iso()
                conn.execute(
                    "UPDATE runs SET status = ?, finished_at = ? WHERE id = ? AND status = 'running'",
                    ("failed", data["finished_at"], run_id),
                )

    log_path = resolve_workspace_path(
        cfg, data["log_path"], must_exist=False, base_root=cfg.workspace_root
    )
    data["output_tail"] = _read_log_tail(log_path, tail_lines=tail_lines)
    return data


def run_hidden_cli(argv: list[str], *, timeout: int | None = None) -> tuple[int, str, str]:
    """Run a local Windows CLI helper without console popup and decode output safely."""
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        argv,
        capture_output=True,
        timeout=timeout,
        creationflags=creation_flags,
    )
    stdout_text, _ = decode_bytes(proc.stdout or b"")
    stderr_text, _ = decode_bytes(proc.stderr or b"")
    return proc.returncode, stdout_text, stderr_text


def cancel_run(cfg: WorkspaceConfig, run_id: str) -> dict[str, Any]:
    """Terminate a running background task process tree on Windows."""
    init_db(cfg)
    with connect_db(cfg.db_path) as conn:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            raise KeyError(f"Run not found: '{run_id}'.")
        data = dict(row)

    pid = data.get("pid")
    terminated = False
    if data["status"] == "running" and pid and _is_pid_alive(pid):
        if os.name == "nt":
            rc, _, _ = run_hidden_cli(["taskkill", "/PID", str(pid), "/T", "/F"])
            terminated = rc == 0
        else:
            os.kill(pid, 9)
            terminated = True

    finished_at = utc_now_iso()
    with connect_db(cfg.db_path) as conn:
        conn.execute(
            "UPDATE runs SET status = 'cancelled', finished_at = COALESCE(finished_at, ?) WHERE id = ?",
            (finished_at, run_id),
        )

    result = get_run_status(cfg, run_id, tail_lines=40)
    result["terminated_process"] = terminated
    return result

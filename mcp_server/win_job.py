"""Win32 Job Object process-tree isolation and CREATE_SUSPENDED child spawn helper."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
from typing import Any

_JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_CREATE_SUSPENDED = 0x00000004
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002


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


class _THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


def _resume_process_threads(pid: int) -> bool:
    """Resume primary/initial suspended threads belonging to ``pid`` on Windows."""
    if os.name != "nt" or pid <= 0:
        return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    invalid_handle = ctypes.c_void_p(-1).value
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    k32.Thread32First.restype = wintypes.BOOL
    k32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    k32.Thread32Next.restype = wintypes.BOOL
    k32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenThread.restype = wintypes.HANDLE
    k32.ResumeThread.argtypes = [wintypes.HANDLE]
    k32.ResumeThread.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if snap is None or snap == invalid_handle:
        return False
    resumed = 0
    try:
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(_THREADENTRY32)
        has_item = bool(k32.Thread32First(snap, ctypes.byref(entry)))
        while has_item:
            if int(entry.th32OwnerProcessID) == pid:
                hthread = k32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if hthread:
                    try:
                        if int(k32.ResumeThread(hthread)) != 0xFFFFFFFF:
                            resumed += 1
                    finally:
                        k32.CloseHandle(hthread)
            entry.dwSize = ctypes.sizeof(_THREADENTRY32)
            has_item = bool(k32.Thread32Next(snap, ctypes.byref(entry)))
    finally:
        k32.CloseHandle(snap)
    return resumed > 0


def spawn_process_in_job(
    argv: list[str],
    *,
    job: WindowsJobObject,
    cwd: str,
    stdout: Any,
    stderr: Any,
    creationflags: int,
    env: dict[str, str],
) -> subprocess.Popen[Any]:
    """Spawn child suspended on Windows, bind to non-breakaway Job Object, then resume."""
    if os.name != "nt":
        return subprocess.Popen(
            argv, cwd=cwd, stdout=stdout, stderr=stderr, creationflags=creationflags, env=env
        )

    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        stdout=stdout,
        stderr=stderr,
        creationflags=creationflags | _CREATE_SUSPENDED,
        env=env,
    )
    if not job.active or not job.assign_pid(proc.pid):
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise RuntimeError(
            "Failed to bind suspended child process to Win32 Job Object; process terminated before execution."
        )
    if not _resume_process_threads(proc.pid):
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise RuntimeError(
            "Failed to resume suspended child process after Win32 Job Object assignment."
        )
    return proc

"""Read-only Git inspection tool constrained strictly to allowlisted roots.

Only exposes ``git_read``. Never invokes a shell and blocks dangerous Git
config/path/protocol flags to prevent argument injection or unintended writes.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from config import WorkspaceConfig
from workspace_fs import decode_bytes, resolve_workspace_path, to_relative_posix

READ_ONLY_ACTIONS = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "rev-parse",
        "ls-files",
        "grep",
        "blame",
    }
)

FIXED_NO_ARG_ACTIONS: dict[str, list[str]] = {
    "branches": ["branch", "-a", "-vv"],
    "remotes": ["remote", "-v"],
    "tags": ["tag", "--list"],
    "stash_list": ["stash", "list"],
}

ALLOWED_ACTIONS = READ_ONLY_ACTIONS | frozenset(FIXED_NO_ARG_ACTIONS.keys())

FORBIDDEN_LONG_FLAGS = frozenset(
    {
        "--config",
        "--config-env",
        "--exec-path",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--template",
        "--upload-pack",
        "--receive-pack",
        "--exec",
        "--ext-diff",
        "--textconv",
        "--gui",
    }
)

_SAFE_GIT_ENV_KEYS = frozenset(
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
        "HOMEDRIVE",
        "HOMEPATH",
        "NUMBER_OF_PROCESSORS",
    }
)

_SENSITIVE_DATA_FILES_RE = re.compile(
    r"(?:owner_credentials\.json|cf_tunnel_token\.txt|oauth\.db|allowed_roots\.json|active_dir\.json|skill_sources\.json)",
    re.IGNORECASE,
)


def _minimal_git_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key.upper() in _SAFE_GIT_ENV_KEYS:
            env[key] = value
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _validate_git_args(cfg: WorkspaceConfig, args: list[str], repo_dir: Path) -> list[str]:
    cleaned_args: list[str] = []
    data_resolved = cfg.data_dir.resolve()
    data_str_norm = str(data_resolved).replace("\\", "/").lower()

    for raw_arg in args:
        if not isinstance(raw_arg, str):
            raise ValueError("All git args must be strings.")
        arg = raw_arg.strip()
        if not arg:
            continue
        if "\x00" in arg:
            raise ValueError("Git argument contains null byte.")

        lower = arg.lower()
        if "file://" in lower:
            raise PermissionError(f"Blocked Git argument containing 'file://': '{arg}'.")

        # Block -c / -C (exact or attached form, e.g. -cfoo=bar or -C/path)
        if arg in ("-c", "-C") or (
            not arg.startswith("--") and (arg.startswith("-c") or arg.startswith("-C"))
        ):
            raise PermissionError(f"Blocked dangerous Git flag: '{arg}'.")

        # Block forbidden long flags (exact or --flag=value)
        for forbidden in FORBIDDEN_LONG_FLAGS:
            if lower == forbidden or lower.startswith(forbidden + "="):
                raise PermissionError(f"Blocked dangerous Git flag: '{arg}'.")

        # Block references to protected data/ directory or sensitive credential files
        arg_norm = arg.replace("\\", "/").lower()
        if _SENSITIVE_DATA_FILES_RE.search(arg) or data_str_norm in arg_norm:
            raise PermissionError(f"Blocked Git argument referencing protected data directory: '{arg}'.")

        # Also check if an argument looks like a path resolving inside data_dir
        if not arg.startswith("-"):
            try:
                candidate = Path(arg)
                resolved_cand = (
                    candidate.resolve() if candidate.is_absolute() else (repo_dir / candidate).resolve()
                )
                if resolved_cand.is_relative_to(data_resolved):
                    raise PermissionError(
                        f"Blocked Git argument resolving inside protected data directory: '{arg}'."
                    )
            except PermissionError:
                raise
            except OSError:
                pass

        cleaned_args.append(arg)
    return cleaned_args


def git_read(
    cfg: WorkspaceConfig,
    action: str = "status",
    *,
    repo_path: str = ".",
    args: list[str] | None = None,
    max_chars: int = 16000,
    timeout_sec: int = 15,
) -> dict[str, Any]:
    """Execute a read-only Git command inside an allowlisted repository directory."""
    act = (action or "").strip().lower()
    if act not in ALLOWED_ACTIONS:
        raise ValueError(
            f"Unsupported git_read action '{action}'. Allowed actions: {sorted(ALLOWED_ACTIONS)}."
        )

    if max_chars < 200 or max_chars > 32000:
        raise ValueError("max_chars must be between 200 and 32000.")
    if timeout_sec < 1 or timeout_sec > 60:
        raise ValueError("timeout_sec must be between 1 and 60.")

    repo_dir = resolve_workspace_path(cfg, repo_path, must_exist=True)
    if not repo_dir.is_dir():
        raise NotADirectoryError(f"repo_path must be an existing directory: '{to_relative_posix(cfg, repo_dir)}'")

    extra_args = list(args or [])
    if act in FIXED_NO_ARG_ACTIONS:
        if any(str(a).strip() for a in extra_args):
            raise PermissionError(
                f"Action '{act}' does not accept extra args to prevent mutating operations."
            )
        git_subcmd = list(FIXED_NO_ARG_ACTIONS[act])
    else:
        validated = _validate_git_args(cfg, extra_args, repo_dir)
        git_subcmd = [act, *validated]

    argv = ["git", "-C", str(repo_dir), *git_subcmd]
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.run(
            argv,
            cwd=str(repo_dir),
            capture_output=True,
            timeout=timeout_sec,
            creationflags=creation_flags,
            env=_minimal_git_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"git {act} timed out after {timeout_sec}s.") from exc

    stdout_text, _ = decode_bytes(proc.stdout or b"")
    stderr_text, _ = decode_bytes(proc.stderr or b"")

    truncated = False
    if len(stdout_text) > max_chars:
        stdout_text = stdout_text[:max_chars] + "\n... [output truncated]"
        truncated = True
    if len(stderr_text) > max_chars:
        stderr_text = stderr_text[:max_chars] + "\n... [stderr truncated]"
        truncated = True

    return {
        "repo_path": to_relative_posix(cfg, repo_dir),
        "resolved_repo_path": str(repo_dir),
        "action": act,
        "exit_code": proc.returncode,
        "ok": proc.returncode == 0,
        "truncated": truncated,
        "stdout": stdout_text,
        "stderr": stderr_text,
    }

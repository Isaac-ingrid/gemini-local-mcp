"""Configuration, directory layout, and allowlisted roots for Gemini Task Workspace."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent
ALLOWED_ROOTS_FILENAME = "allowed_roots.json"
ACTIVE_DIR_FILENAME = "active_dir.json"
SKILL_SOURCES_FILENAME = "skill_sources.json"
RUNTIME_CONFIG_FILENAME = "runtime.json"
VALID_EXEC_PROFILES = frozenset({"standard", "read_only"})
_TRUE_BOOL_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSE_BOOL_STRINGS = frozenset({"0", "false", "no", "off"})

_WINDOWS_SYSTEM_DIRS = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "users",
        "$recycle.bin",
        "system volume information",
    }
)


@dataclass(frozen=True)
class WorkspaceConfig:
    """Resolved paths and execution policy for the task workspace."""

    repo_root: Path
    workspace_root: Path
    data_dir: Path
    db_path: Path
    inbox_dir: Path
    tasks_dir: Path
    artifacts_dir: Path
    schedules_dir: Path
    exec_mode: str
    exec_profile: str = "standard"

    @property
    def allowed_roots_file(self) -> Path:
        return self.data_dir / ALLOWED_ROOTS_FILENAME

    @property
    def active_dir_file(self) -> Path:
        return self.data_dir / ACTIVE_DIR_FILENAME

    @property
    def skill_sources_file(self) -> Path:
        return self.data_dir / SKILL_SOURCES_FILENAME

    @property
    def runtime_config_file(self) -> Path:
        """Server policy only; launcher state_home/runtime.json is never a policy source."""
        return self.data_dir / RUNTIME_CONFIG_FILENAME


def _is_unsafe_root(path: Path, data_dir: Path) -> bool:
    """Reject drive roots, core OS directories, or paths overlapping sensitive data_dir."""
    resolved = path.resolve()
    # Reject filesystem root (e.g. C:\, D:\, /)
    if resolved == resolved.parent:
        return True
    # Reject top-level Windows OS directories (e.g. C:\Windows, C:\Users)
    parts = resolved.parts
    if os.name == "nt" and len(parts) == 2 and parts[1].lower() in _WINDOWS_SYSTEM_DIRS:
        return True
    # Reject anything equal to, inside, or containing the sensitive data_dir
    data_resolved = data_dir.resolve()
    if resolved == data_resolved or resolved.is_relative_to(data_resolved) or data_resolved.is_relative_to(resolved):
        return True
    return False


def _sanitize_alias(raw: str, fallback_path: Path, existing: set[str]) -> str:
    base = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw or fallback_path.name or "root").strip()).strip("_").lower()
    if not base:
        base = "root"
    alias = base
    idx = 2
    while alias in existing:
        alias = f"{base}_{idx}"
        idx += 1
    return alias


def _parse_env_roots() -> list[tuple[str, str]]:
    raw = os.environ.get("GEMINI_TASK_ALLOWED_ROOTS", "").strip()
    if not raw:
        return []
    pairs: list[tuple[str, str]] = []
    for chunk in raw.split(";"):
        item = chunk.strip()
        if not item:
            continue
        if "=" in item:
            left, right = item.split("=", 1)
            # Distinguish alias=D:\path from bare paths
            if right.strip() and not left.strip().endswith(":"):
                pairs.append((left.strip(), right.strip()))
                continue
        pairs.append(("", item))
    return pairs


def load_allowed_roots(cfg: WorkspaceConfig) -> dict[str, Path]:
    """Load owner-approved root directories (always including default ``workspace``).

    Reads ``data/allowed_roots.json`` live on each call so local owner edits take
    effect without restarting the server. Never writable by remote MCP tools.
    """
    roots: dict[str, Path] = {"workspace": cfg.workspace_root.resolve()}
    seen_paths: set[Path] = {cfg.workspace_root.resolve()}

    candidates: list[tuple[str, str]] = []
    if cfg.allowed_roots_file.exists():
        try:
            payload = json.loads(cfg.allowed_roots_file.read_text(encoding="utf-8-sig"))
            raw_roots: Any = payload.get("roots", {}) if isinstance(payload, dict) else {}
            if isinstance(raw_roots, dict):
                for alias, path_val in raw_roots.items():
                    if isinstance(path_val, str) and path_val.strip():
                        candidates.append((str(alias), path_val.strip()))
            elif isinstance(raw_roots, list):
                for item in raw_roots:
                    if isinstance(item, str) and item.strip():
                        candidates.append(("", item.strip()))
                    elif isinstance(item, dict) and isinstance(item.get("path"), str):
                        candidates.append((str(item.get("alias", "")), item["path"].strip()))
        except Exception:
            # Fail closed to built-in workspace_root if config is malformed.
            pass

    candidates.extend(_parse_env_roots())

    for raw_alias, raw_path in candidates:
        try:
            resolved = Path(raw_path).expanduser().resolve()
        except OSError:
            continue
        if resolved in seen_paths:
            continue
        if _is_unsafe_root(resolved, cfg.data_dir):
            continue
        alias = _sanitize_alias(raw_alias, resolved, set(roots.keys()))
        roots[alias] = resolved
        seen_paths.add(resolved)

    return roots


def get_active_dir(cfg: WorkspaceConfig) -> Path:
    """Return the current active working directory (validated against allowed roots)."""
    allowed = load_allowed_roots(cfg)
    if cfg.active_dir_file.exists():
        try:
            payload = json.loads(cfg.active_dir_file.read_text(encoding="utf-8-sig"))
            saved = payload.get("active_dir", "") if isinstance(payload, dict) else ""
            if isinstance(saved, str) and saved.strip():
                candidate = Path(saved).resolve()
                if candidate.is_dir() and any(
                    candidate.is_relative_to(root) for root in allowed.values()
                ):
                    return candidate
        except Exception:
            pass
    return cfg.workspace_root.resolve()


def save_active_dir(cfg: WorkspaceConfig, directory: Path) -> Path:
    """Persist a validated active working directory inside ``data/active_dir.json``."""
    resolved = directory.resolve()
    allowed = load_allowed_roots(cfg)
    if not any(resolved.is_relative_to(root) for root in allowed.values()):
        raise PermissionError(f"Directory is outside allowlisted roots: '{resolved}'")
    if not resolved.is_dir():
        raise NotADirectoryError(f"Target is not an existing directory: '{resolved}'")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.active_dir_file.write_text(
        json.dumps({"active_dir": str(resolved)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return resolved


def _default_state_home(repo_root: Path) -> Path:
    """Prefer separated ~/.gemini-local-mcp state dir when present and repo-local data/ is absent."""
    home_state = (Path.home() / ".gemini-local-mcp").resolve()
    if not (repo_root / "data").exists() and (home_state / "data").exists():
        return home_state
    return repo_root


def _normalize_exec_profile(raw: str) -> str:
    val = (raw or "").strip().lower()
    if not val:
        return ""
    if val in VALID_EXEC_PROFILES:
        return val
    return "read_only"


def _read_exec_profile_from_file(runtime_file: Path) -> str:
    if not runtime_file.is_file():
        return ""
    try:
        payload = json.loads(runtime_file.read_text(encoding="utf-8-sig"))
        if isinstance(payload, dict) and "exec_profile" in payload:
            raw_val = payload.get("exec_profile")
            return _normalize_exec_profile("" if raw_val is None else str(raw_val))
    except Exception:
        return "read_only"
    return ""


def get_effective_exec_profile(cfg: WorkspaceConfig) -> str:
    """Resolve active execution profile ('standard' or 'read_only'), reading data/runtime.json live."""
    if _normalize_exec_profile(cfg.exec_profile) == "read_only":
        return "read_only"
    env_prof = _normalize_exec_profile(os.environ.get("GEMINI_TASK_EXEC_PROFILE", ""))
    if env_prof:
        return env_prof
    rt_prof = _read_exec_profile_from_file(cfg.runtime_config_file)
    if rt_prof:
        return rt_prof
    return "standard"


def assert_mutating_profile_allowed(cfg: WorkspaceConfig, operation: str = "mutation") -> None:
    """Raise PermissionError when effective exec_profile is 'read_only'."""
    if get_effective_exec_profile(cfg) == "read_only":
        raise PermissionError(
            f"EXEC_PROFILE_READ_ONLY: '{operation}' is disabled while exec_profile is 'read_only'."
        )


def is_remote_slim_tools_enabled(cfg: WorkspaceConfig) -> bool:
    """Return True when remote_mode should hide legacy search/batch-read declarations overlapped by workspace_code_pack."""
    env_raw = os.environ.get("GEMINI_TASK_REMOTE_SLIM_TOOLS", "").strip().lower()
    if env_raw in _TRUE_BOOL_STRINGS:
        return True
    if env_raw in _FALSE_BOOL_STRINGS:
        return False
    if cfg.runtime_config_file.is_file():
        try:
            payload = json.loads(cfg.runtime_config_file.read_text(encoding="utf-8-sig"))
            if isinstance(payload, dict):
                value = payload.get("remote_slim_tools", False)
                if isinstance(value, bool):
                    return value
                if isinstance(value, str):
                    return value.strip().lower() in _TRUE_BOOL_STRINGS
        except Exception:
            return False
    return False


def load_config() -> WorkspaceConfig:
    """Resolve workspace configuration from environment variables or defaults."""
    repo_root = Path(
        os.environ.get("GEMINI_TASK_REPO_ROOT", str(DEFAULT_REPO_ROOT))
    ).resolve()
    state_home = _default_state_home(repo_root)
    workspace_root = Path(
        os.environ.get("GEMINI_TASK_WORKSPACE_ROOT", str(state_home / "workspace"))
    ).resolve()
    data_dir = Path(
        os.environ.get("GEMINI_TASK_DATA_DIR", str(state_home / "data"))
    ).resolve()
    exec_mode = os.environ.get("WORKSPACE_EXEC_MODE", "workspace_only").strip() or "workspace_only"
    exec_profile = (
        _normalize_exec_profile(os.environ.get("GEMINI_TASK_EXEC_PROFILE", ""))
        or _read_exec_profile_from_file(data_dir / RUNTIME_CONFIG_FILENAME)
        or "standard"
    )

    return WorkspaceConfig(
        repo_root=repo_root,
        workspace_root=workspace_root,
        data_dir=data_dir,
        db_path=data_dir / "tasks.db",
        inbox_dir=workspace_root / "inbox",
        tasks_dir=workspace_root / "tasks",
        artifacts_dir=workspace_root / "artifacts",
        schedules_dir=workspace_root / "schedules",
        exec_mode=exec_mode,
        exec_profile=exec_profile,
    )


def ensure_layout(cfg: WorkspaceConfig) -> WorkspaceConfig:
    """Create required workspace and data directories if missing."""
    for directory in (
        cfg.workspace_root,
        cfg.inbox_dir,
        cfg.tasks_dir,
        cfg.artifacts_dir,
        cfg.schedules_dir,
        cfg.data_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    return cfg

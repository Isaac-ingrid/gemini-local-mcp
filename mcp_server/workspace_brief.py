"""Compact single-call project snapshot (roots + Git + top-level tree + key docs)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import git_tools
from config import WorkspaceConfig, get_active_dir, load_allowed_roots
from path_guards import is_protected_secret_file
from workspace_fs import (
    _find_owning_root,
    read_text,
    resolve_workspace_path,
    to_relative_posix,
)

SKIP_BRIEF_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)

BRIEF_KEY_FILES: tuple[str, ...] = (
    "AGENTS.md",
    "GEMINI.md",
    "CLAUDE.md",
    "README.md",
    "pyproject.toml",
    "package.json",
)

MAX_BRIEF_KEY_FILE_TOTAL_CHARS = 6_000
MAX_BRIEF_DIRTY_FILES = 25


def _probe_git_summary(cfg: WorkspaceConfig, target: Path) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "is_git_repo": False,
        "branch": "",
        "dirty_count": 0,
        "dirty_files": [],
        "recent_commits": [],
    }
    try:
        st_res = git_tools.git_read(
            cfg,
            "status",
            repo_path=str(target),
            args=["--porcelain=v1", "-b"],
            max_chars=4000,
            timeout_sec=4,
        )
    except Exception:
        return summary

    if not st_res.get("ok"):
        return summary

    summary["is_git_repo"] = True
    lines = [ln.rstrip() for ln in str(st_res.get("stdout", "")).splitlines() if ln.strip()]
    if lines and lines[0].startswith("## "):
        header = lines[0][3:].strip()
        if header.startswith("No commits yet on "):
            summary["branch"] = header[len("No commits yet on ") :].strip()
        elif "..." in header:
            summary["branch"] = header.split("...", 1)[0].strip()
        else:
            summary["branch"] = header
        dirty = lines[1:]
    else:
        dirty = lines

    summary["dirty_count"] = len(dirty)
    summary["dirty_files"] = dirty[:MAX_BRIEF_DIRTY_FILES]

    try:
        log_res = git_tools.git_read(
            cfg,
            "log",
            repo_path=str(target),
            args=["--oneline", "-n", "5"],
            max_chars=1500,
            timeout_sec=4,
        )
        if log_res.get("ok"):
            summary["recent_commits"] = [
                ln.strip()
                for ln in str(log_res.get("stdout", "")).splitlines()
                if ln.strip()
            ][:5]
    except Exception:
        pass

    return summary


def build_workspace_brief(
    cfg: WorkspaceConfig,
    path: str = ".",
    *,
    max_entries: int = 60,
    include_key_files: bool = True,
    max_key_file_lines: int = 40,
) -> dict[str, Any]:
    """Return a compact one-call snapshot of a directory: roots, Git, entries, and key docs."""
    if max_entries < 1 or max_entries > 200:
        raise ValueError("max_entries must be between 1 and 200.")
    if max_key_file_lines < 1 or max_key_file_lines > 120:
        raise ValueError("max_key_file_lines must be between 1 and 120.")

    allowed = load_allowed_roots(cfg)
    data_resolved = cfg.data_dir.resolve()
    target = resolve_workspace_path(cfg, path, must_exist=True)
    if not target.is_dir():
        raise NotADirectoryError(f"Not a directory: '{to_relative_posix(cfg, target)}'")

    owner = _find_owning_root(target, allowed)
    owning_root = owner[1] if owner else cfg.workspace_root.resolve()

    entries: list[dict[str, Any]] = []
    truncated_entries = False
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if item.name in SKIP_BRIEF_DIRS:
            continue
        try:
            resolved_item = item.resolve()
            if (
                not resolved_item.is_relative_to(owning_root)
                or resolved_item.is_relative_to(data_resolved)
            ):
                continue
            is_dir = resolved_item.is_dir()
            size_bytes = 0 if is_dir else resolved_item.stat().st_size
        except OSError:
            continue

        if len(entries) >= max_entries:
            truncated_entries = True
            break
        entries.append(
            {
                "name": item.name,
                "type": "dir" if is_dir else "file",
                "size_bytes": size_bytes,
            }
        )

    key_files: list[dict[str, Any]] = []
    remaining_chars = MAX_BRIEF_KEY_FILE_TOTAL_CHARS
    if include_key_files:
        for fname in BRIEF_KEY_FILES:
            cand = target / fname
            if not cand.is_file() or is_protected_secret_file(cand):
                continue
            if remaining_chars <= 0:
                break
            try:
                item_data = read_text(cfg, str(cand), start_line=1, max_lines=max_key_file_lines)
            except Exception:
                continue
            preview = item_data["content"]
            truncated = bool(item_data["truncated"])
            if len(preview) > remaining_chars:
                preview = preview[:remaining_chars]
                truncated = True
                remaining_chars = 0
            else:
                remaining_chars -= len(preview)
            key_files.append(
                {
                    "name": fname,
                    "path": item_data["path"],
                    "sha256": item_data["sha256"],
                    "total_lines": item_data["total_lines"],
                    "truncated": truncated,
                    "preview": preview,
                }
            )

    return {
        "directory": to_relative_posix(cfg, target),
        "resolved_directory": str(target),
        "active_dir": str(get_active_dir(cfg)),
        "allowed_roots": [{"alias": k, "path": str(v)} for k, v in allowed.items()],
        "git": _probe_git_summary(cfg, target),
        "entry_count": len(entries),
        "entries_truncated": truncated_entries,
        "entries": entries,
        "key_files": key_files,
    }

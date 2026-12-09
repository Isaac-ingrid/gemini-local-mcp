"""Sandboxed workspace file operations constrained strictly to allowlisted roots."""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import os
import secrets
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import windows_recycle
from config import WorkspaceConfig, get_active_dir, load_allowed_roots, save_active_dir
from path_guards import (
    ALLOWED_SECRET_TEMPLATES,
    PROTECTED_SECRET_EXACT_NAMES,
    PROTECTED_SECRET_GLOBS,
    PROTECTED_SECRET_SUFFIXES,
    is_protected_secret_file,
)

PROTECTED_ROOT_SUBDIRS = frozenset({"inbox", "tasks", "artifacts", "schedules"})
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_READ_FILE_BYTES = 8 * 1024 * 1024
MAX_READ_RETURN_BYTES = 48 * 1024
MAX_BATCH_PATHS = 10
MAX_BATCH_TOTAL_CHARS = 48_000
MAX_WRITE_BATCH_FILES = 12
MAX_WRITE_BATCH_TOTAL_BYTES = 512 * 1024
MAX_PATCH_BATCH_ITEMS = 12
MAX_PATCH_DIFF_CHARS = 8_000
MAX_BATCH_PATCH_DIFF_CHARS = 12_000
MAX_DELETE_FILE_BYTES = 256 * 1024 * 1024
DELETE_TOKEN_TTL_SEC = 180

ACTIVE_CONTEXT_PROBE_FILES: tuple[str, ...] = (
    "README.md",
    "AGENTS.md",
    "GEMINI.md",
    "CLAUDE.md",
    "pyproject.toml",
    "package.json",
)

_DELETE_TOKENS_LOCK = threading.Lock()
_DELETE_TOKENS: dict[str, dict[str, Any]] = {}


def _find_owning_root(path: Path, allowed_roots: dict[str, Path]) -> tuple[str, Path] | None:
    """Return the most specific allowlisted ``(alias, root_path)`` containing ``path``."""
    resolved = path.resolve()
    matches: list[tuple[str, Path]] = []
    for alias, root in allowed_roots.items():
        if resolved.is_relative_to(root):
            matches.append((alias, root))
    if not matches:
        return None
    matches.sort(key=lambda item: len(str(item[1])), reverse=True)
    return matches[0]


def _raw_candidate_path(
    cfg: WorkspaceConfig,
    path_str: str = ".",
    *,
    base_root: Path | None = None,
) -> Path:
    """Build the un-resolved candidate path prior to symlink traversal."""
    allowed = load_allowed_roots(cfg)
    cleaned = path_str.strip() or "."
    if base_root is None and cleaned != ".":
        alias_key = cleaned[1:] if cleaned.startswith("@") else cleaned
        if alias_key in allowed:
            return allowed[alias_key]
    raw_path = Path(cleaned)
    if raw_path.is_absolute():
        return raw_path
    anchor = base_root.resolve() if base_root is not None else get_active_dir(cfg)
    return anchor / raw_path


def resolve_workspace_path(
    cfg: WorkspaceConfig,
    path_str: str = ".",
    *,
    must_exist: bool = False,
    base_root: Path | None = None,
) -> Path:
    """Resolve a user-supplied path strictly within owner-allowlisted roots.

    - Absolute paths (e.g. ``D:\\project\\app.py``) are allowed iff they resolve
      inside an allowlisted root.
    - Relative paths resolve against ``base_root`` (when given) or the active
      working directory (``get_active_dir(cfg)``), and cannot traverse outside
      the owning allowlisted root.
    - Any path resolving inside ``cfg.data_dir`` is unconditionally rejected.
    """
    if "\x00" in path_str:
        raise ValueError("Path contains null byte.")

    allowed = load_allowed_roots(cfg)
    cleaned = path_str.strip() or "."

    # Allow root alias shorthand (e.g. "project" or "@project")
    if base_root is None and cleaned != ".":
        alias_key = cleaned[1:] if cleaned.startswith("@") else cleaned
        if alias_key in allowed:
            candidate = allowed[alias_key]
            resolved = candidate.resolve(strict=must_exist)
            if resolved.is_relative_to(cfg.data_dir.resolve()):
                raise PermissionError("Access denied: sensitive data directory is protected.")
            return resolved

    raw_path = Path(cleaned)
    if raw_path.is_absolute():
        candidate = raw_path
        expected_root: Path | None = None
    else:
        anchor = base_root.resolve() if base_root is not None else get_active_dir(cfg)
        owner = _find_owning_root(anchor, allowed)
        expected_root = owner[1] if owner else cfg.workspace_root.resolve()
        candidate = anchor / raw_path

    resolved = candidate.resolve(strict=False)

    if resolved.is_relative_to(cfg.data_dir.resolve()):
        raise PermissionError("Access denied: sensitive data directory is protected.")

    if expected_root is not None:
        if not resolved.is_relative_to(expected_root):
            raise PermissionError(
                f"Access denied: '{path_str}' escapes active root '{expected_root}'."
            )
    else:
        if _find_owning_root(resolved, allowed) is None:
            allowed_list = ", ".join(f"{k}={v}" for k, v in allowed.items())
            raise PermissionError(
                f"Access denied: '{path_str}' resolves outside allowlisted roots ({allowed_list})."
            )

    if must_exist:
        resolved = candidate.resolve(strict=True)
    return resolved


def to_relative_posix(cfg: WorkspaceConfig, path: Path) -> str:
    """Return workspace-relative POSIX path for default workspace, or absolute POSIX for extra roots."""
    resolved = path.resolve()
    ws_root = cfg.workspace_root.resolve()
    if resolved.is_relative_to(ws_root):
        rel = resolved.relative_to(ws_root).as_posix()
        return rel or "."
    return resolved.as_posix()


def _collect_active_context(active_dir: Path) -> dict[str, Any]:
    """Probe lightweight Git status and top-level docs for ``active_dir`` (silent on error)."""
    top_level_files: list[str] = []
    try:
        if active_dir.is_dir():
            for filename in ACTIVE_CONTEXT_PROBE_FILES:
                if (active_dir / filename).is_file():
                    top_level_files.append(filename)
    except OSError:
        pass

    is_git_repo = False
    git_branch = ""
    git_dirty_count = 0

    try:
        if active_dir.is_dir():
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            env = {
                k: v
                for k, v in os.environ.items()
                if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "USERPROFILE", "COMSPEC"}
            }
            env["GIT_TERMINAL_PROMPT"] = "0"
            proc = subprocess.run(
                ["git", "-C", str(active_dir), "status", "--porcelain=v1", "-b"],
                capture_output=True,
                timeout=2,
                creationflags=creation_flags,
                env=env,
            )
            if proc.returncode == 0:
                is_git_repo = True
                out_text, _ = decode_bytes(proc.stdout or b"")
                lines = [ln for ln in out_text.splitlines() if ln.strip()]
                if lines and lines[0].startswith("## "):
                    header = lines[0][3:].strip()
                    if header.startswith("No commits yet on "):
                        git_branch = header[len("No commits yet on "):].strip()
                    elif "..." in header:
                        git_branch = header.split("...", 1)[0].strip()
                    else:
                        git_branch = header
                    git_dirty_count = max(0, len(lines) - 1)
                else:
                    git_dirty_count = len(lines)
    except Exception:
        pass

    return {
        "is_git_repo": is_git_repo,
        "git_branch": git_branch,
        "git_dirty_count": git_dirty_count,
        "top_level_files": top_level_files,
    }


def list_allowed_roots_info(cfg: WorkspaceConfig) -> dict[str, Any]:
    """Return all allowlisted roots, current active directory, and lightweight active_context."""
    allowed = load_allowed_roots(cfg)
    active = get_active_dir(cfg)
    owner = _find_owning_root(active, allowed)
    roots_list = [
        {
            "alias": alias,
            "path": str(root),
            "exists": root.is_dir(),
            "is_default": alias == "workspace",
            "is_active_root": bool(owner and owner[0] == alias),
        }
        for alias, root in allowed.items()
    ]
    return {
        "active_dir": str(active),
        "active_root_alias": owner[0] if owner else "workspace",
        "allowed_roots_config": str(cfg.allowed_roots_file),
        "count": len(roots_list),
        "roots": roots_list,
        "active_context": _collect_active_context(active),
    }


def set_active_directory(cfg: WorkspaceConfig, path: str) -> dict[str, Any]:
    """Switch the active working directory to an allowlisted root or subdirectory within it."""
    if not path or not path.strip():
        raise ValueError("path must not be empty.")
    target = resolve_workspace_path(cfg, path, must_exist=True)
    if not target.is_dir():
        raise NotADirectoryError(f"Not a directory: '{to_relative_posix(cfg, target)}'")
    saved = save_active_dir(cfg, target)
    info = list_allowed_roots_info(cfg)
    info["switched_to"] = str(saved)
    return info


def _iso_mtime(stat_result: os.stat_result) -> str:
    return datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc).isoformat()


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _assert_not_protected_secret(cfg: WorkspaceConfig, target: Path, raw_hint: str = "") -> None:
    if is_protected_secret_file(target) or (raw_hint and is_protected_secret_file(raw_hint)):
        label = to_relative_posix(cfg, target)
        raise PermissionError(
            f"Access denied: protected credential or private-key file '{label}'."
        )


def _atomic_write_bytes(
    cfg: WorkspaceConfig,
    target: Path,
    raw_bytes: bytes,
    *,
    raw_candidate: Path | None = None,
) -> None:
    """Atomically write bytes via a same-directory temp file + fsync + os.replace."""
    if raw_candidate is not None and os.path.lexists(raw_candidate):
        if windows_recycle.is_symlink_or_reparse_point(raw_candidate):
            raise PermissionError("Refusing to write through symbolic link or reparse point.")
    if os.path.lexists(target) and windows_recycle.is_symlink_or_reparse_point(target):
        raise PermissionError("Refusing to write to symbolic link or reparse point.")

    allowed = load_allowed_roots(cfg)
    resolved_target = target.resolve()
    if resolved_target in set(allowed.values()):
        raise ValueError("Cannot overwrite an allowlisted root directory as a file.")
    if resolved_target.is_relative_to(cfg.data_dir.resolve()):
        raise PermissionError("Access denied: sensitive data directory is protected.")
    _assert_not_protected_secret(
        cfg,
        resolved_target,
        raw_hint=str(raw_candidate) if raw_candidate is not None else "",
    )
    if resolved_target.exists() and resolved_target.is_dir():
        raise IsADirectoryError(f"Target path is a directory: '{to_relative_posix(cfg, resolved_target)}'")

    resolved_target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp-write-", dir=str(resolved_target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, resolved_target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def list_entries(
    cfg: WorkspaceConfig,
    path: str = ".",
    *,
    recursive: bool = False,
    max_entries: int = 200,
) -> dict[str, Any]:
    """List files and subdirectories inside an allowlisted directory."""
    allowed = load_allowed_roots(cfg)
    data_resolved = cfg.data_dir.resolve()
    target = resolve_workspace_path(cfg, path, must_exist=True)
    if not target.is_dir():
        raise NotADirectoryError(f"Not a directory: '{to_relative_posix(cfg, target)}'")

    owner = _find_owning_root(target, allowed)
    owning_root = owner[1] if owner else cfg.workspace_root.resolve()

    entries: list[dict[str, Any]] = []
    truncated = False
    iterator = target.rglob("*") if recursive else target.iterdir()

    for item in sorted(iterator, key=lambda p: (not p.is_dir(), p.as_posix().lower())):
        # Re-verify symlinked children do not escape the owning allowlisted root.
        try:
            resolved_item = item.resolve()
            if not resolved_item.is_relative_to(owning_root) or resolved_item.is_relative_to(data_resolved):
                continue
            st = resolved_item.stat()
        except OSError:
            continue

        if len(entries) >= max_entries:
            truncated = True
            break

        entries.append(
            {
                "path": to_relative_posix(cfg, resolved_item),
                "type": "dir" if resolved_item.is_dir() else "file",
                "size_bytes": 0 if resolved_item.is_dir() else st.st_size,
                "modified_at": _iso_mtime(st),
            }
        )

    return {
        "directory": to_relative_posix(cfg, target),
        "resolved_directory": str(target),
        "count": len(entries),
        "truncated": truncated,
        "entries": entries,
    }


def decode_bytes(raw: bytes) -> tuple[str, str]:
    """Decode bytes using UTF-8 with CP936/GBK fallback for Windows tools."""
    for encoding in ("utf-8", "utf-8-sig", "cp936"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def read_text(
    cfg: WorkspaceConfig,
    path: str,
    *,
    start_line: int = 1,
    max_lines: int = 200,
    max_return_bytes: int = MAX_READ_RETURN_BYTES,
) -> dict[str, Any]:
    """Read a slice of a text file inside an allowlisted root, returning its SHA-256."""
    if start_line < 1:
        raise ValueError("start_line must be >= 1.")
    if max_lines < 1 or max_lines > 2000:
        raise ValueError("max_lines must be between 1 and 2000.")

    target = resolve_workspace_path(cfg, path, must_exist=True)
    _assert_not_protected_secret(cfg, target, raw_hint=path)
    if not target.is_file():
        raise IsADirectoryError(f"Not a file: '{to_relative_posix(cfg, target)}'")

    st = target.stat()
    if st.st_size > MAX_READ_FILE_BYTES:
        raise ValueError(
            f"File exceeds maximum readable text size ({MAX_READ_FILE_BYTES} bytes): "
            f"'{to_relative_posix(cfg, target)}' ({st.st_size} bytes)."
        )

    raw = target.read_bytes()
    if b"\x00" in raw[:4096]:
        raise ValueError(f"Refusing to read binary file '{to_relative_posix(cfg, target)}' as text.")

    sha256 = _sha256_bytes(raw)
    text, encoding = decode_bytes(raw)
    lines = text.splitlines()
    total_lines = len(lines)

    start_idx = start_line - 1
    end_idx = min(start_idx + max_lines, total_lines)
    sliced = lines[start_idx:end_idx]
    truncated = end_idx < total_lines

    # Enforce return payload byte limit (48 KiB) to protect context window.
    kept_lines: list[str] = []
    used_bytes = 0
    for idx, line in enumerate(sliced):
        sep_bytes = 1 if idx > 0 else 0
        line_bytes = len(line.encode("utf-8"))
        if used_bytes + sep_bytes + line_bytes > max_return_bytes:
            if not kept_lines:
                # Single line exceeds budget: trim safely at UTF-8 char boundary.
                budget = max(256, max_return_bytes)
                trimmed = line.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
                kept_lines.append(trimmed)
            truncated = True
            break
        kept_lines.append(line)
        used_bytes += sep_bytes + line_bytes

    content = "\n".join(kept_lines)
    actual_end_line = start_idx + len(kept_lines)

    return {
        "path": to_relative_posix(cfg, target),
        "encoding": encoding,
        "sha256": sha256,
        "start_line": start_line,
        "end_line": actual_end_line,
        "total_lines": total_lines,
        "truncated": truncated,
        "content": content,
    }


def read_text_batch(
    cfg: WorkspaceConfig,
    paths: list[str],
    *,
    max_lines_per_file: int = 120,
    max_total_chars: int = MAX_BATCH_TOTAL_CHARS,
) -> dict[str, Any]:
    """Read up to 10 text files in one call under a unified character cap."""
    if not paths:
        raise ValueError("paths must not be empty.")
    if max_lines_per_file < 1 or max_lines_per_file > 2000:
        raise ValueError("max_lines_per_file must be between 1 and 2000.")

    unique_paths: list[str] = []
    seen: set[str] = set()
    for raw_p in paths:
        cleaned = (raw_p or "").strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique_paths.append(cleaned)

    if not unique_paths:
        raise ValueError("paths must contain at least one non-empty path.")
    if len(unique_paths) > MAX_BATCH_PATHS:
        raise ValueError(f"At most {MAX_BATCH_PATHS} unique paths are allowed per batch.")

    results: list[dict[str, Any]] = []
    remaining_chars = max(1000, max_total_chars)
    truncated_by_total_limit = False

    for p in unique_paths:
        try:
            item = read_text(cfg, p, start_line=1, max_lines=max_lines_per_file)
        except Exception as exc:
            results.append({"path": p, "ok": False, "error": str(exc)})
            continue

        content = item["content"]
        if len(content) > remaining_chars:
            item["content"] = content[: max(0, remaining_chars)]
            item["truncated"] = True
            truncated_by_total_limit = True
            remaining_chars = 0
        else:
            remaining_chars -= len(content)

        results.append({"ok": True, **item})

    succeeded = sum(1 for r in results if r.get("ok"))
    return {
        "count": len(results),
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
        "truncated_by_total_limit": truncated_by_total_limit,
        "files": results,
    }


def write_text(
    cfg: WorkspaceConfig,
    path: str,
    content: str,
    *,
    mode: str = "overwrite",
) -> dict[str, Any]:
    """Atomically write or append UTF-8 text to a file inside an allowlisted root."""
    if mode not in ("overwrite", "append"):
        raise ValueError("mode must be 'overwrite' or 'append'.")

    raw_candidate = _raw_candidate_path(cfg, path)
    if os.path.lexists(raw_candidate) and windows_recycle.is_symlink_or_reparse_point(raw_candidate):
        raise PermissionError("Refusing to write through symbolic link or reparse point.")

    allowed = load_allowed_roots(cfg)
    target = resolve_workspace_path(cfg, path, must_exist=False)
    if target in set(allowed.values()):
        raise ValueError("Cannot overwrite an allowlisted root directory as a file.")
    if target.exists() and target.is_dir():
        raise IsADirectoryError(f"Target path is a directory: '{to_relative_posix(cfg, target)}'")

    content_bytes = content.encode("utf-8")
    if mode == "append" and target.exists():
        new_bytes = target.read_bytes() + content_bytes
    else:
        new_bytes = content_bytes

    _atomic_write_bytes(cfg, target, new_bytes, raw_candidate=raw_candidate)

    return {
        "path": to_relative_posix(cfg, target),
        "mode": mode,
        "chars_written": len(content),
        "size_bytes": target.stat().st_size,
        "sha256": _sha256_bytes(new_bytes),
    }


def patch_text(
    cfg: WorkspaceConfig,
    path: str,
    expected_sha256: str,
    old_text: str,
    new_text: str,
    *,
    start_line: int = 0,
) -> dict[str, Any]:
    """Apply a surgical, SHA-256 optimistic-locked, unique-match patch atomically."""
    if not expected_sha256 or not expected_sha256.strip():
        raise ValueError("expected_sha256 must not be empty.")
    if not old_text:
        raise ValueError("old_text must not be empty.")
    if start_line < 0:
        raise ValueError("start_line must be >= 0.")

    raw_candidate = _raw_candidate_path(cfg, path)
    if os.path.lexists(raw_candidate) and windows_recycle.is_symlink_or_reparse_point(raw_candidate):
        raise PermissionError("Refusing to patch through symbolic link or reparse point.")

    target = resolve_workspace_path(cfg, path, must_exist=True)
    _assert_not_protected_secret(cfg, target, raw_hint=path)
    rel = to_relative_posix(cfg, target)
    if not target.is_file():
        raise IsADirectoryError(f"Not a file: '{rel}'")

    st = target.stat()
    if st.st_size > MAX_READ_FILE_BYTES:
        raise ValueError(
            f"File exceeds maximum patchable text size ({MAX_READ_FILE_BYTES} bytes): '{rel}'."
        )

    raw = target.read_bytes()
    if b"\x00" in raw[:4096]:
        raise ValueError(f"Refusing to patch binary file '{rel}'.")

    current_sha256 = _sha256_bytes(raw)
    if current_sha256.lower() != expected_sha256.strip().lower():
        raise ValueError(
            f"SHA-256 mismatch for '{rel}': expected '{expected_sha256.strip()}', "
            f"actual '{current_sha256}'. Call workspace_read again to refresh content and sha256."
        )

    text, encoding = decode_bytes(raw)
    uses_crlf = "\r\n" in text
    norm_text = text.replace("\r\n", "\n")
    norm_old = old_text.replace("\r\n", "\n")
    norm_new = new_text.replace("\r\n", "\n")

    matches: list[tuple[int, int]] = []
    search_from = 0
    while True:
        idx = norm_text.find(norm_old, search_from)
        if idx == -1:
            break
        line_no = norm_text.count("\n", 0, idx) + 1
        matches.append((idx, line_no))
        search_from = idx + 1

    if start_line > 0:
        matches = [m for m in matches if m[1] == start_line]

    if not matches:
        hint = f" starting at line {start_line}" if start_line > 0 else ""
        raise ValueError(f"old_text was not found in '{rel}'{hint}.")
    if len(matches) > 1:
        match_lines = [m[1] for m in matches[:10]]
        raise ValueError(
            f"old_text matched {len(matches)} locations in '{rel}' (lines {match_lines}). "
            "Provide more surrounding context or specify an exact start_line."
        )

    match_idx, match_line = matches[0]
    updated_norm = norm_text[:match_idx] + norm_new + norm_text[match_idx + len(norm_old) :]
    updated_text = updated_norm.replace("\n", "\r\n") if uses_crlf else updated_norm

    if encoding == "utf-8-sig":
        new_raw = updated_text.encode("utf-8-sig")
    elif encoding == "cp936":
        try:
            new_raw = updated_text.encode("cp936")
        except UnicodeEncodeError:
            new_raw = updated_text.encode("utf-8")
    else:
        new_raw = updated_text.encode("utf-8")

    _atomic_write_bytes(cfg, target, new_raw, raw_candidate=raw_candidate)
    new_sha256 = _sha256_bytes(new_raw)

    old_end_line = match_line + norm_old.count("\n")
    new_end_line = match_line + norm_new.count("\n")

    diff_lines = list(
        difflib.unified_diff(
            norm_text.splitlines(),
            updated_norm.splitlines(),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            lineterm="",
            n=3,
        )
    )
    diff_text = "\n".join(diff_lines)
    if len(diff_text) > MAX_PATCH_DIFF_CHARS:
        diff_text = diff_text[:MAX_PATCH_DIFF_CHARS] + "\n... [diff truncated]"

    return {
        "path": rel,
        "old_sha256": current_sha256,
        "new_sha256": new_sha256,
        "start_line": match_line,
        "old_end_line": old_end_line,
        "new_end_line": new_end_line,
        "size_bytes": len(new_raw),
        "diff": diff_text,
    }


def write_text_batch(
    cfg: WorkspaceConfig,
    files: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate and atomically write up to 12 UTF-8 text files in one call."""
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a non-empty list of file objects.")
    if len(files) > MAX_WRITE_BATCH_FILES:
        raise ValueError(f"At most {MAX_WRITE_BATCH_FILES} files are allowed per batch.")

    allowed = load_allowed_roots(cfg)
    allowed_roots_set = set(allowed.values())
    seen_targets: set[Path] = set()
    validated: list[tuple[str, str, str]] = []
    total_bytes = 0

    for idx, item in enumerate(files):
        if not isinstance(item, dict):
            raise ValueError(f"files[{idx}] must be an object with 'path' and 'content'.")

        raw_path = item.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"files[{idx}].path must be a non-empty string.")
        cleaned_path = raw_path.strip()

        content = item.get("content")
        if not isinstance(content, str):
            raise ValueError(f"files[{idx}].content must be a string.")

        mode = item.get("mode", "overwrite")
        if not isinstance(mode, str) or mode not in ("overwrite", "append"):
            raise ValueError(f"files[{idx}].mode must be 'overwrite' or 'append'.")

        total_bytes += len(content.encode("utf-8"))
        if total_bytes > MAX_WRITE_BATCH_TOTAL_BYTES:
            raise ValueError(
                f"Batch total content exceeds {MAX_WRITE_BATCH_TOTAL_BYTES} bytes."
            )

        raw_candidate = _raw_candidate_path(cfg, cleaned_path)
        if os.path.lexists(raw_candidate) and windows_recycle.is_symlink_or_reparse_point(raw_candidate):
            raise PermissionError(
                f"Refusing to write through symbolic link or reparse point: '{cleaned_path}'."
            )

        target = resolve_workspace_path(cfg, cleaned_path, must_exist=False)
        _assert_not_protected_secret(cfg, target, raw_hint=cleaned_path)
        if target in allowed_roots_set:
            raise ValueError("Cannot overwrite an allowlisted root directory as a file.")
        if target.exists() and target.is_dir():
            raise IsADirectoryError(
                f"Target path is a directory: '{to_relative_posix(cfg, target)}'"
            )
        if target in seen_targets:
            raise ValueError(
                f"Duplicate target path in batch: '{to_relative_posix(cfg, target)}'."
            )
        seen_targets.add(target)
        validated.append((cleaned_path, content, mode))

    results: list[dict[str, Any]] = []
    for cleaned_path, content, mode in validated:
        results.append(write_text(cfg, cleaned_path, content, mode=mode))

    return {
        "count": len(results),
        "succeeded": len(results),
        "failed": 0,
        "total_bytes_written": sum(r["size_bytes"] for r in results),
        "files": results,
    }


def _parse_batch_start_line(raw_value: Any, idx: int) -> int:
    """Parse an optional start_line field from a batch patch item."""
    if raw_value is None or raw_value == "":
        return 0
    if isinstance(raw_value, bool):
        raise ValueError(f"patches[{idx}].start_line must be an integer >= 0.")
    if isinstance(raw_value, int):
        parsed = raw_value
    elif isinstance(raw_value, str) and raw_value.strip().isdigit():
        parsed = int(raw_value.strip())
    else:
        raise ValueError(f"patches[{idx}].start_line must be an integer >= 0.")
    if parsed < 0:
        raise ValueError(f"patches[{idx}].start_line must be >= 0.")
    return parsed


def patch_text_batch(
    cfg: WorkspaceConfig,
    patches: list[dict[str, Any]],
    *,
    stop_on_error: bool = False,
) -> dict[str, Any]:
    """Apply up to 12 SHA-256 optimistic-locked patches in one call.

    Multiple patches targeting the same file in one batch may reuse the initial
    SHA-256 obtained before the batch; once the first patch succeeds, subsequent
    patches for that file automatically chain onto the newly written SHA-256.
    """
    if not isinstance(patches, list) or not patches:
        raise ValueError("patches must be a non-empty list of patch objects.")
    if len(patches) > MAX_PATCH_BATCH_ITEMS:
        raise ValueError(f"At most {MAX_PATCH_BATCH_ITEMS} patches are allowed per batch.")

    results: list[dict[str, Any]] = []
    initial_sha_by_target: dict[Path, str] = {}
    latest_sha_by_target: dict[Path, str] = {}
    remaining_diff_chars = MAX_BATCH_PATCH_DIFF_CHARS
    diff_truncated_by_total_limit = False

    for idx, item in enumerate(patches):
        raw_path_label = ""
        try:
            if not isinstance(item, dict):
                raise ValueError(
                    f"patches[{idx}] must be an object with 'path', 'expected_sha256', 'old_text', and 'new_text'."
                )

            raw_path = item.get("path")
            if isinstance(raw_path, str):
                raw_path_label = raw_path.strip()
            if not isinstance(raw_path, str) or not raw_path_label:
                raise ValueError(f"patches[{idx}].path must be a non-empty string.")

            expected_sha256 = item.get("expected_sha256")
            if not isinstance(expected_sha256, str) or not expected_sha256.strip():
                raise ValueError(f"patches[{idx}].expected_sha256 must be a non-empty string.")

            old_text = item.get("old_text")
            if not isinstance(old_text, str) or not old_text:
                raise ValueError(f"patches[{idx}].old_text must be a non-empty string.")

            new_text = item.get("new_text")
            if not isinstance(new_text, str):
                raise ValueError(f"patches[{idx}].new_text must be a string.")

            start_line = _parse_batch_start_line(item.get("start_line", 0), idx)

            target = resolve_workspace_path(cfg, raw_path_label, must_exist=True)
            effective_sha = expected_sha256.strip()
            if (
                target in initial_sha_by_target
                and effective_sha.lower() == initial_sha_by_target[target].lower()
            ):
                effective_sha = latest_sha_by_target[target]

            res = patch_text(
                cfg,
                raw_path_label,
                effective_sha,
                old_text,
                new_text,
                start_line=start_line,
            )

            if target not in initial_sha_by_target:
                initial_sha_by_target[target] = res["old_sha256"]
            latest_sha_by_target[target] = res["new_sha256"]

            diff_text = res["diff"]
            if len(diff_text) > remaining_diff_chars:
                if remaining_diff_chars > 0:
                    res["diff"] = diff_text[:remaining_diff_chars] + "\n... [batch diff truncated]"
                else:
                    res["diff"] = "... [batch diff truncated]"
                remaining_diff_chars = 0
                diff_truncated_by_total_limit = True
            else:
                remaining_diff_chars -= len(diff_text)

            results.append({"index": idx, "ok": True, **res})
        except Exception as exc:
            results.append(
                {
                    "index": idx,
                    "path": raw_path_label,
                    "ok": False,
                    "error": str(exc),
                }
            )
            if stop_on_error:
                break

    succeeded = sum(1 for r in results if r.get("ok"))
    return {
        "count": len(results),
        "requested": len(patches),
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
        "stopped_early": bool(stop_on_error and len(results) < len(patches)),
        "diff_truncated_by_total_limit": diff_truncated_by_total_limit,
        "results": results,
    }


def search_text(
    cfg: WorkspaceConfig,
    query: str,
    *,
    path: str = ".",
    glob_pattern: str = "*",
    case_sensitive: bool = False,
    max_matches: int = 50,
) -> dict[str, Any]:
    """Search text files under an allowlisted directory for a substring."""
    if not query:
        raise ValueError("query must not be empty.")
    if max_matches < 1 or max_matches > 500:
        raise ValueError("max_matches must be between 1 and 500.")

    allowed = load_allowed_roots(cfg)
    data_resolved = cfg.data_dir.resolve()
    search_root = resolve_workspace_path(cfg, path, must_exist=True)
    if search_root.is_file():
        _assert_not_protected_secret(cfg, search_root, raw_hint=path)
    owner = _find_owning_root(search_root, allowed)
    owning_root = owner[1] if owner else cfg.workspace_root.resolve()
    needle = query if case_sensitive else query.lower()

    candidates = [search_root] if search_root.is_file() else sorted(search_root.rglob("*"))
    matches: list[dict[str, Any]] = []
    truncated = False

    for item in candidates:
        try:
            resolved_item = item.resolve()
            if (
                not resolved_item.is_relative_to(owning_root)
                or resolved_item.is_relative_to(data_resolved)
                or not resolved_item.is_file()
                or is_protected_secret_file(resolved_item)
            ):
                continue
            if not fnmatch.fnmatch(resolved_item.name, glob_pattern):
                continue
            if resolved_item.stat().st_size > MAX_SEARCH_FILE_BYTES:
                continue
            raw = resolved_item.read_bytes()
        except OSError:
            continue

        if b"\x00" in raw[:4096]:
            continue

        text, _ = decode_bytes(raw)
        rel_path = to_relative_posix(cfg, resolved_item)
        for line_no, line in enumerate(text.splitlines(), start=1):
            haystack = line if case_sensitive else line.lower()
            if needle in haystack:
                matches.append(
                    {
                        "path": rel_path,
                        "line": line_no,
                        "text": line[:300],
                    }
                )
                if len(matches) >= max_matches:
                    truncated = True
                    return {
                        "query": query,
                        "root": to_relative_posix(cfg, search_root),
                        "count": len(matches),
                        "truncated": truncated,
                        "matches": matches,
                    }

    return {
        "query": query,
        "root": to_relative_posix(cfg, search_root),
        "count": len(matches),
        "truncated": truncated,
        "matches": matches,
    }


def _prune_expired_delete_tokens(now: float) -> None:
    expired = [tok for tok, rec in _DELETE_TOKENS.items() if rec["expires_at"] <= now]
    for tok in expired:
        _DELETE_TOKENS.pop(tok, None)


def delete_entry(
    cfg: WorkspaceConfig,
    path: str,
    *,
    mode: str = "preview",
    confirmation_token: str = "",
    recycle_fn: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Two-step safe deletion of a single regular file into Windows Recycle Bin.

    - ``mode="preview"``: validates guards and returns a 180-second one-time
      ``confirmation_token`` bound to the file's stat signature and SHA-256.
    - ``mode="trash"``: consumes ``confirmation_token``, re-verifies the file has
      not changed since preview, and moves it to the Windows Recycle Bin.
    """
    if mode not in ("preview", "trash"):
        raise ValueError("mode must be 'preview' or 'trash'.")

    raw_candidate = _raw_candidate_path(cfg, path)
    if os.path.lexists(raw_candidate) and windows_recycle.is_symlink_or_reparse_point(raw_candidate):
        raise PermissionError(f"Refusing to delete symbolic link or directory junction: '{path}'.")

    allowed = load_allowed_roots(cfg)
    target = resolve_workspace_path(cfg, path, must_exist=True)
    _assert_not_protected_secret(cfg, target, raw_hint=path)
    rel = to_relative_posix(cfg, target)

    if target in set(allowed.values()):
        raise PermissionError(f"Protected allowlisted root directory cannot be deleted: '{target}'.")
    if target.is_relative_to(cfg.workspace_root.resolve()) and rel in PROTECTED_ROOT_SUBDIRS:
        raise PermissionError(f"Protected workspace directory cannot be deleted: '{rel}'.")
    if any(part.lower() == ".git" for part in target.parts):
        raise PermissionError(f"Refusing to delete Git metadata path: '{rel}'.")
    if windows_recycle.is_symlink_or_reparse_point(target):
        raise PermissionError(f"Refusing to delete symbolic link or reparse point: '{rel}'.")
    if target.is_dir() or not target.is_file():
        raise PermissionError(
            f"workspace_delete only allows deleting a single regular file; directories are rejected: '{rel}'."
        )

    st = target.stat()
    if st.st_size > MAX_DELETE_FILE_BYTES:
        raise ValueError(
            f"File exceeds maximum deletable size ({MAX_DELETE_FILE_BYTES} bytes): '{rel}' ({st.st_size} bytes)."
        )

    file_sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    file_sha256 = _sha256_file(target)
    now = time.time()

    if mode == "preview":
        token = secrets.token_urlsafe(24)
        with _DELETE_TOKENS_LOCK:
            _prune_expired_delete_tokens(now)
            while len(_DELETE_TOKENS) >= 128:
                _DELETE_TOKENS.pop(next(iter(_DELETE_TOKENS)))
            _DELETE_TOKENS[token] = {
                "path": str(target),
                "sig": file_sig,
                "sha256": file_sha256,
                "expires_at": now + DELETE_TOKEN_TTL_SEC,
            }
        return {
            "mode": "preview",
            "path": rel,
            "absolute_path": str(target),
            "size_bytes": st.st_size,
            "sha256": file_sha256,
            "confirmation_token": token,
            "expires_in_sec": DELETE_TOKEN_TTL_SEC,
            "deleted": False,
            "instruction": (
                "Call workspace_delete again with mode='trash' and this confirmation_token "
                f"within {DELETE_TOKEN_TTL_SEC} seconds to move the file to the Windows Recycle Bin."
            ),
        }

    # mode == "trash"
    tok = (confirmation_token or "").strip()
    if not tok:
        raise PermissionError(
            "confirmation_token is required when mode='trash'. Call workspace_delete(mode='preview') first."
        )

    with _DELETE_TOKENS_LOCK:
        _prune_expired_delete_tokens(now)
        record = _DELETE_TOKENS.pop(tok, None)

    if not record or record["expires_at"] <= now:
        raise PermissionError(
            "Invalid or expired confirmation_token. Call workspace_delete(mode='preview') again."
        )
    if record["path"] != str(target):
        raise PermissionError(
            "confirmation_token does not match target path. Call workspace_delete(mode='preview') for this file."
        )
    if record["sig"] != file_sig or record["sha256"] != file_sha256:
        raise ValueError(
            f"File '{rel}' changed after preview; deletion aborted. Call workspace_delete(mode='preview') again."
        )

    mover = recycle_fn or windows_recycle.move_file_to_recycle_bin
    recycle_res = mover(target)

    return {
        "mode": "trash",
        "deleted": rel,
        "absolute_path": str(target),
        "recycled": bool(recycle_res.get("recycled", True)),
        "sha256": file_sha256,
        "recovery_note": "File moved to Windows Recycle Bin and can be restored from Recycle Bin.",
    }

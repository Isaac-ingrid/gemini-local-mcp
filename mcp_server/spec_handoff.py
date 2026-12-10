"""Web-to-local spec handoff writer anchored strictly to workspace/inbox/."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import git_tools
import scheduler
import fs_guard
from path_guards import is_protected_secret_file
from config import WorkspaceConfig, assert_mutating_profile_allowed
from task_board import utc_now_iso
from workspace_fs import (
    _atomic_write_bytes,
    _sha256_bytes,
    resolve_workspace_path,
    to_relative_posix,
)

LATEST_SPEC_FILENAME = "LATEST_SPEC.json"
MAX_SPEC_BYTES = 256 * 1024
MAX_SPEC_STATUS_CONTENT_CHARS = 32_000


def _slugify(raw: str, fallback_seed: str) -> str:
    ascii_part = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    if ascii_part:
        return ascii_part[:48].strip("-") or "spec"
    digest = hashlib.sha1(fallback_seed.encode("utf-8")).hexdigest()[:8]
    return f"handoff-{digest}"


def _probe_git_head(cfg: WorkspaceConfig, resolved_repo: Path) -> tuple[str, str]:
    """Best-effort read-only probe of current short SHA and branch via git_tools."""
    commit = ""
    branch = ""
    try:
        res_sha = git_tools.git_read(
            cfg,
            "rev-parse",
            repo_path=str(resolved_repo),
            args=["--short", "HEAD"],
            timeout_sec=5,
        )
        if res_sha.get("ok"):
            commit = str(res_sha.get("stdout", "")).strip()
        res_branch = git_tools.git_read(
            cfg,
            "rev-parse",
            repo_path=str(resolved_repo),
            args=["--abbrev-ref", "HEAD"],
            timeout_sec=5,
        )
        if res_branch.get("ok"):
            branch = str(res_branch.get("stdout", "")).strip()
    except Exception:
        pass
    return commit, branch


def write_spec_handoff(
    cfg: WorkspaceConfig,
    *,
    title: str,
    target_repo: str,
    content: str,
    slug: str = "",
    base_commit: str = "",
    base_branch: str = "",
    notify: bool = True,
) -> dict[str, Any]:
    """Persist a handoff spec atomically inside workspace/inbox/ regardless of active_dir."""
    assert_mutating_profile_allowed(cfg, "spec_handoff")
    clean_title = (title or "").strip()
    if not clean_title:
        raise ValueError("title must not be empty.")

    clean_content = (content or "").strip()
    if not clean_content:
        raise ValueError("content must not be empty.")

    if not target_repo or not target_repo.strip():
        raise ValueError("target_repo must not be empty.")
    resolved_repo = resolve_workspace_path(cfg, target_repo, must_exist=True)
    if not resolved_repo.is_dir():
        raise NotADirectoryError(
            f"target_repo must be an existing directory: '{to_relative_posix(cfg, resolved_repo)}'"
        )

    probed_commit, probed_branch = _probe_git_head(cfg, resolved_repo)
    effective_commit = (base_commit or "").strip() or probed_commit
    effective_branch = (base_branch or "").strip() or probed_branch

    inbox_dir = cfg.inbox_dir.resolve()
    inbox_dir.mkdir(parents=True, exist_ok=True)

    date_prefix = datetime.now().strftime("%Y%m%d")
    safe_slug = _slugify(slug or clean_title, clean_title)
    spec_filename = f"spec-{date_prefix}-{safe_slug}.md"
    spec_path = (inbox_dir / spec_filename).resolve()
    if not spec_path.is_relative_to(inbox_dir):
        raise PermissionError("Spec handoff path escaped inbox directory.")

    spec_bytes = (clean_content + "\n").encode("utf-8")
    if len(spec_bytes) > MAX_SPEC_BYTES:
        raise ValueError(f"Spec content exceeds {MAX_SPEC_BYTES} bytes.")

    _atomic_write_bytes(cfg, spec_path, spec_bytes)
    spec_sha256 = _sha256_bytes(spec_bytes)

    now_iso = utc_now_iso()
    pointer_path = (inbox_dir / LATEST_SPEC_FILENAME).resolve()
    pointer_payload = {
        "schema_version": 1,
        "status": "ready",
        "title": clean_title,
        "slug": safe_slug,
        "spec_filename": spec_filename,
        "spec_path": str(spec_path),
        "spec_rel_path": to_relative_posix(cfg, spec_path),
        "spec_sha256": spec_sha256,
        "target_repo": str(resolved_repo),
        "base_branch": effective_branch,
        "base_commit": effective_commit,
        "probed_commit": probed_commit,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    pointer_bytes = (json.dumps(pointer_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(cfg, pointer_path, pointer_bytes)

    notif_res: dict[str, Any] = {"sent": False, "skipped": not notify}
    if notify:
        try:
            notif_res = scheduler.send_windows_notification(
                f"Spec 就绪: {clean_title}",
                f"{spec_filename} -> {resolved_repo.name} ({effective_commit or 'no-git'})",
            )
        except Exception as exc:
            notif_res = {"sent": False, "method": "error", "error": str(exc)}

    return {
        "status": "ready",
        "title": clean_title,
        "spec_path": str(spec_path),
        "spec_rel_path": to_relative_posix(cfg, spec_path),
        "latest_pointer_path": str(pointer_path),
        "spec_sha256": spec_sha256,
        "target_repo": str(resolved_repo),
        "base_branch": effective_branch,
        "base_commit": effective_commit,
        "notification": notif_res,
    }


def _probe_repo_git_snapshot(
    cfg: WorkspaceConfig,
    target_repo_str: str,
    base_commit: str,
) -> dict[str, Any]:
    """Read-only probe of target repo HEAD, baseline drift, and working-tree dirty files."""
    snapshot: dict[str, Any] = {
        "repo_accessible": False,
        "current_head": "",
        "current_branch": "",
        "head_matches_base": False,
        "commits_since_base": [],
        "dirty_files": [],
        "dirty_count": 0,
    }
    if not target_repo_str or not target_repo_str.strip():
        return snapshot

    try:
        resolved_repo = resolve_workspace_path(cfg, target_repo_str, must_exist=True)
        if not resolved_repo.is_dir():
            return snapshot
    except Exception as exc:
        snapshot["probe_error"] = str(exc)
        return snapshot

    snapshot["repo_accessible"] = True
    current_head, current_branch = _probe_git_head(cfg, resolved_repo)
    snapshot["current_head"] = current_head
    snapshot["current_branch"] = current_branch

    clean_base = (base_commit or "").strip()
    if clean_base and current_head and re.fullmatch(r"[0-9a-fA-F]{4,40}", clean_base):
        matches = current_head.lower().startswith(clean_base.lower()) or clean_base.lower().startswith(
            current_head.lower()
        )
        snapshot["head_matches_base"] = matches
        if not matches:
            try:
                log_res = git_tools.git_read(
                    cfg,
                    "log",
                    repo_path=str(resolved_repo),
                    args=["--oneline", "-n", "20", f"{clean_base}..HEAD"],
                    timeout_sec=5,
                )
                if log_res.get("ok"):
                    snapshot["commits_since_base"] = [
                        ln.strip()
                        for ln in str(log_res.get("stdout", "")).splitlines()
                        if ln.strip()
                    ]
            except Exception:
                pass

    try:
        st_res = git_tools.git_read(
            cfg,
            "status",
            repo_path=str(resolved_repo),
            args=["--porcelain"],
            timeout_sec=5,
        )
        if st_res.get("ok"):
            dirty = [
                ln.rstrip()
                for ln in str(st_res.get("stdout", "")).splitlines()
                if ln.strip()
            ]
            snapshot["dirty_files"] = dirty
            snapshot["dirty_count"] = len(dirty)
    except Exception:
        pass

    return snapshot


def read_spec_status(
    cfg: WorkspaceConfig,
    *,
    include_spec_content: bool = False,
) -> dict[str, Any]:
    """Read workspace/inbox/LATEST_SPEC.json status, completion receipt, and live Git drift."""
    inbox_dir = cfg.inbox_dir.absolute()
    fs_guard.verify_no_reparse_ancestors(inbox_dir, cfg.workspace_root)
    pointer_path = inbox_dir / LATEST_SPEC_FILENAME
    if not pointer_path.exists():
        return {
            "exists": False,
            "status": "empty",
            "latest_pointer_path": str(pointer_path),
        }

    if is_protected_secret_file(pointer_path):
        raise PermissionError("Access denied: protected credential or private-key file.")
    raw_pointer = fs_guard.read_verified_file_snapshot(
        cfg, pointer_path, boundary_root=inbox_dir, max_bytes=MAX_SPEC_BYTES
    ).raw.decode("utf-8-sig")
    try:
        data = json.loads(raw_pointer)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {LATEST_SPEC_FILENAME}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{LATEST_SPEC_FILENAME} must contain a JSON object.")

    spec_filename = str(data.get("spec_filename", "") or "").strip()
    candidate_spec: Path | None = None
    if spec_filename:
        cand = inbox_dir / Path(spec_filename).name
        if cand.is_relative_to(inbox_dir):
            candidate_spec = cand
    if candidate_spec is None and data.get("spec_path"):
        cand = Path(str(data["spec_path"])).absolute()
        if cand.is_relative_to(inbox_dir):
            candidate_spec = cand

    spec_file_exists = bool(candidate_spec and candidate_spec.is_file())
    target_repo_str = str(data.get("target_repo", "") or "")
    base_commit = str(data.get("base_commit", "") or "")
    git_snapshot = _probe_repo_git_snapshot(cfg, target_repo_str, base_commit)

    raw_changed = data.get("changed_files")
    changed_files = (
        [str(item) for item in raw_changed if str(item).strip()]
        if isinstance(raw_changed, list)
        else []
    )

    result: dict[str, Any] = {
        "exists": True,
        "status": str(data.get("status", "unknown") or "unknown"),
        "title": str(data.get("title", "") or ""),
        "slug": str(data.get("slug", "") or ""),
        "spec_filename": spec_filename,
        "spec_path": str(candidate_spec) if candidate_spec else str(data.get("spec_path", "") or ""),
        "spec_file_exists": spec_file_exists,
        "spec_sha256": str(data.get("spec_sha256", "") or ""),
        "latest_pointer_path": str(pointer_path),
        "target_repo": target_repo_str,
        "base_branch": str(data.get("base_branch", "") or ""),
        "base_commit": base_commit,
        "created_at": str(data.get("created_at", "") or ""),
        "updated_at": str(data.get("updated_at", "") or ""),
        "completed_at": str(data.get("completed_at", "") or ""),
        "verification_summary": str(data.get("verification_summary", "") or ""),
        "changed_files": changed_files,
        "git": git_snapshot,
    }

    if include_spec_content:
        if spec_file_exists and candidate_spec is not None:
            if is_protected_secret_file(candidate_spec):
                raise PermissionError("Access denied: protected credential or private-key file.")
            full_text = fs_guard.read_verified_file_snapshot(
                cfg, candidate_spec, boundary_root=inbox_dir, max_bytes=MAX_SPEC_BYTES
            ).raw.decode("utf-8-sig")
            truncated = len(full_text) > MAX_SPEC_STATUS_CONTENT_CHARS
            result["spec_content"] = (
                full_text[:MAX_SPEC_STATUS_CONTENT_CHARS] if truncated else full_text
            )
            result["spec_content_truncated"] = truncated
        else:
            result["spec_content"] = ""
            result["spec_content_truncated"] = False

    return result

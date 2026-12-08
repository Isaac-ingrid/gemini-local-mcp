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
from config import WorkspaceConfig
from task_board import utc_now_iso
from workspace_fs import (
    _atomic_write_bytes,
    _sha256_bytes,
    resolve_workspace_path,
    to_relative_posix,
)

LATEST_SPEC_FILENAME = "LATEST_SPEC.json"
MAX_SPEC_BYTES = 256 * 1024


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

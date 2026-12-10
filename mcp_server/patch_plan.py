"""Two-stage single-baseline surgical patch preview and single-file commit engine."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

import fs_guard
import patch_core
import workspace_fs
from file_baseline import verify_baseline
from write_lock import workspace_write_lock
from config import WorkspaceConfig, assert_mutating_profile_allowed, load_allowed_roots
from path_guards import is_protected_secret_file
from tool_registry import client_error_text

PREVIEW_TTL_SEC = 300
COMMITTED_RECEIPT_TTL_SEC = 1800
MAX_STORED_PLANS = 128
MAX_PREVIEW_EDITS = 8
MAX_CANDIDATE_TOTAL_BYTES = 2 * 1024 * 1024
MAX_PREVIEW_FILE_DIFF_CHARS = 4_000
MAX_PREVIEW_TOTAL_DIFF_CHARS = 12_000
TRANSIENT_REPLACE_BACKOFF_SEC: tuple[float, ...] = (0.05, 0.15, 0.30)
TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32})

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PREVIEW_ID_RE = re.compile(r"^pp_[0-9a-f]{24}$")
_REQUIRED_EDIT_KEYS = frozenset({"path", "expected_sha256", "old_text", "new_text"})
MULTI_FILE_NEXT_ACTION = (
    "Create a new preview for one file at a time and commit each separately (not a multi-file transaction), "
    "or hand-write a complete spec for local execution via spec_handoff; spec_handoff does not consume preview_id."
)

from patch_schemas import PATCH_PREVIEW_INPUT_SCHEMA, PATCH_COMMIT_INPUT_SCHEMA


def _plans_dir(cfg: WorkspaceConfig) -> Path:
    return (cfg.data_dir / "patch_plans").resolve()


@contextmanager
def _edit_error_context(idx: int, item: Any):
    """Keep caller-supplied relative location while redacting OS/validation details."""
    label = ""
    if isinstance(item, dict) and isinstance(item.get("path"), str):
        try:
            label = fs_guard.ensure_strict_relative_path(item["path"]).replace("\\", "/")
        except (OSError, ValueError):
            pass  # Invalid/absolute input must never become a location label.
    try:
        yield
    except (OSError, ValueError) as exc:
        location = f"edits[{idx}]" + (f" rel_path={label!r}" if label else "")
        kind = PermissionError if isinstance(exc, PermissionError) else (OSError if isinstance(exc, OSError) else ValueError)
        raise kind(f"{location}: {client_error_text(exc)}") from exc


def _validate_edit_item(idx: int, item: Any) -> tuple[str, str, str, str]:
    if not isinstance(item, dict):
        raise ValueError(f"INVALID_EDIT_SCHEMA: edits[{idx}] must be an object.")
    keys = set(item.keys())
    if keys != _REQUIRED_EDIT_KEYS:
        missing, extra = sorted(_REQUIRED_EDIT_KEYS - keys), sorted(keys - _REQUIRED_EDIT_KEYS)
        raise ValueError(
            f"INVALID_EDIT_SCHEMA: edits[{idx}] must have exact keys {sorted(_REQUIRED_EDIT_KEYS)} "
            f"(missing={missing}, extra={extra})."
        )
    for key in ("path", "expected_sha256", "old_text", "new_text"):
        if type(item[key]) is not str:
            raise ValueError(f"INVALID_EDIT_SCHEMA: edits[{idx}].{key} must be a string.")

    raw_rel = item["path"].strip()
    if not raw_rel:
        raise ValueError(f"INVALID_EDIT_SCHEMA: edits[{idx}].path must be non-empty.")
    validated_rel = fs_guard.ensure_strict_relative_path(raw_rel)

    sha = item["expected_sha256"].strip().lower()
    if not _SHA256_HEX_RE.match(sha):
        raise ValueError(f"INVALID_SHA256_FORMAT: edits[{idx}].expected_sha256 must be a 64-character hex string.")
    if not item["old_text"]:
        raise ValueError(f"INVALID_EDIT_SCHEMA: edits[{idx}].old_text must be non-empty.")
    return validated_rel, sha, item["old_text"], item["new_text"]


def _resolve_project_root(cfg: WorkspaceConfig, project_path: str) -> Path:
    project_root = fs_guard.resolve_guarded_path(cfg, project_path, must_exist=True)
    if not project_root.is_dir():
        raise NotADirectoryError("project_path must resolve to an existing directory.")
    owner = fs_guard.find_owning_root(project_root, load_allowed_roots(cfg))
    if owner is None:
        raise PermissionError("Access denied: project_path is outside allowlisted roots.")
    fs_guard.verify_no_reparse_ancestors(project_root, owner[1])
    return project_root


def _save_plan_record(plans_dir: Path, preview_id: str, record: dict[str, Any]) -> None:
    plans_dir.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".plan-", dir=str(plans_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, plans_dir / f"{preview_id}.json")
        if os.name != "nt":
            directory_fd = os.open(plans_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _prune_plans(plans_dir: Path, now: float) -> None:
    if not plans_dir.is_dir():
        return
    survivors: list[tuple[float, Path]] = []
    for fp in plans_dir.glob("pp_*.json"):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            if data.get("status") in ("COMMITTING", "RECOVERY_REQUIRED"):
                continue  # Never discard an unresolved write intent.
            if float(data.get("expires_at", 0.0)) <= now:
                fp.unlink(missing_ok=True)
            else:
                survivors.append((float(data.get("created_at", 0.0)), fp))
        except OSError:
            continue
        except Exception:
            try:
                fp.unlink(missing_ok=True)
            except OSError:
                pass
    if len(survivors) >= MAX_STORED_PLANS:
        survivors.sort(key=lambda item: item[0])
        for _, old_fp in survivors[: len(survivors) - MAX_STORED_PLANS + 1]:
            try:
                old_fp.unlink(missing_ok=True)
            except OSError:
                pass


def preview_patch_plan(
    cfg: WorkspaceConfig,
    *,
    edits: list[dict[str, Any]],
    project_path: str = ".",
    clock_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Validate 1..8 single-baseline edits in memory with compile checks and persist a short-lived preview plan."""
    assert_mutating_profile_allowed(cfg, "workspace_patch_preview")
    if not isinstance(edits, list) or not (1 <= len(edits) <= MAX_PREVIEW_EDITS):
        raise ValueError(f"INVALID_EDIT_SCHEMA: edits must be a list of 1 to {MAX_PREVIEW_EDITS} edit objects.")

    project_root = _resolve_project_root(cfg, project_path)
    seen_physical_ids: dict[tuple[int, int], str] = {}
    seen_norm_paths: dict[str, str] = {}
    stored_edits: list[dict[str, Any]] = []
    preview_files: list[dict[str, Any]] = []
    total_candidate_bytes = 0
    remaining_diff_chars = MAX_PREVIEW_TOTAL_DIFF_CHARS

    for idx, item in enumerate(edits):
        with _edit_error_context(idx, item):
            validated_rel, expected_sha, old_text, new_text = _validate_edit_item(idx, item)
            target = fs_guard.resolve_guarded_path(cfg, validated_rel, must_exist=True, base_root=project_root)
            if target.is_dir():
                raise IsADirectoryError(f"Target in edits[{idx}] is a directory: '{validated_rel}'")
            if is_protected_secret_file(target) or is_protected_secret_file(validated_rel):
                raise PermissionError("Access denied: protected credential or private-key file.")

            snap = fs_guard.read_verified_file_snapshot(
                cfg, target, boundary_root=project_root, max_bytes=workspace_fs.MAX_READ_FILE_BYTES, reject_hardlinks=True
            )
            rel_posix = target.relative_to(project_root).as_posix()
            phys_key = (snap.identity.volume_serial, snap.identity.file_index)
            norm_final = os.path.normcase(str(snap.identity.final_path))
            prev_hit = (seen_physical_ids.get(phys_key) if phys_key != (0, 0) else None) or seen_norm_paths.get(norm_final)
            if prev_hit is not None:
                raise ValueError(
                    f"DUPLICATE_PHYSICAL_FILE: edits[{idx}] ('{rel_posix}') targets the same physical file as "
                    f"'{prev_hit}'; at most one edit per physical file is allowed."
                )
            seen_physical_ids[phys_key] = rel_posix
            seen_norm_paths[norm_final] = rel_posix

            computed = patch_core.compute_surgical_patch(
                snap.raw, snap.sha256, rel_posix,
                expected_sha256=expected_sha, old_text=old_text, new_text=new_text,
                start_line=0, max_diff_chars=MAX_PREVIEW_FILE_DIFF_CHARS, check_syntax=True,
            )
        new_raw: bytes = computed["new_raw"]
        total_candidate_bytes += len(new_raw)
        if total_candidate_bytes > MAX_CANDIDATE_TOTAL_BYTES:
            raise ValueError(
                f"CANDIDATE_SIZE_EXCEEDED: edits[{idx}] rel_path={rel_posix!r}: "
                f"combined candidates exceed {MAX_CANDIDATE_TOTAL_BYTES} bytes. Next: split into smaller previews."
            )

        diff_text = str(computed["diff"])
        if len(diff_text) > remaining_diff_chars:
            diff_text = (
                diff_text[:remaining_diff_chars] + "\n... [preview diff truncated]"
                if remaining_diff_chars > 0 else "... [preview diff truncated]"
            )
            remaining_diff_chars = 0
        else:
            remaining_diff_chars -= len(diff_text)

        line_meta = {
            "size_bytes": len(new_raw),
            "start_line": computed["start_line"],
            "old_end_line": computed["old_end_line"],
            "new_end_line": computed["new_end_line"],
        }
        stored_edits.append({
            "rel_path": rel_posix,
            "volume_serial": snap.identity.volume_serial,
            "file_index": snap.identity.file_index,
            "base_sha256": snap.sha256,
            "candidate_sha256": computed["new_sha256"],
            "candidate_b64": base64.b64encode(new_raw).decode("ascii"),
            **line_meta,
        })
        preview_files.append({
            "rel_path": rel_posix,
            "old_sha256": snap.sha256,
            "new_sha256": computed["new_sha256"],
            "encoding": computed["encoding"],
            "diff": diff_text,
            **line_meta,
        })

    now = float(clock_fn())
    preview_id = f"pp_{secrets.token_hex(12)}"
    committable = len(stored_edits) == 1
    record = {
        "schema_version": 1, "preview_id": preview_id, "status": "READY",
        "created_at": now, "expires_at": now + PREVIEW_TTL_SEC,
        "project_root": str(project_root), "committable": committable,
        "edits": stored_edits, "commit_receipt": None,
    }
    plans_dir = _plans_dir(cfg)
    with workspace_write_lock(cfg):
        _prune_plans(plans_dir, now)
        _save_plan_record(plans_dir, preview_id, record)

    return {
        "preview_id": preview_id,
        "status": "PREVIEW_READY",
        "project_root": project_root.name or str(project_root),
        "file_count": len(preview_files),
        "committable": committable,
        "commit_mode": "single_file_direct" if committable else "multi_file_preview_only",
        "expires_in_sec": PREVIEW_TTL_SEC,
        "files": preview_files,
        "next_action": "Call workspace_patch_commit with this preview_id within 300s." if committable else MULTI_FILE_NEXT_ACTION,
    }


def _replace_with_bounded_retry(
    tmp_path: Path, target: Path, rel_path: str,
    *, replace_fn: Callable[[Path | str, Path | str], None], sleep_fn: Callable[[float], None],
    before_replace: Callable[[], Any] = lambda: None,
) -> None:
    for attempt in range(len(TRANSIENT_REPLACE_BACKOFF_SEC) + 1):
        before_replace()
        try:
            replace_fn(tmp_path, target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) in TRANSIENT_WINERRORS and attempt < len(TRANSIENT_REPLACE_BACKOFF_SEC):
                before_replace()
                sleep_fn(TRANSIENT_REPLACE_BACKOFF_SEC[attempt])
                continue
            raise PermissionError(
                f"TRANSIENT_LOCK_EXHAUSTED [ABORTED_NO_WRITE]: Failed to replace '{rel_path}' due to file lock."
            ) from exc


def commit_patch_plan(
    cfg: WorkspaceConfig,
    preview_id: str,
    *,
    clock_fn: Callable[[], float] = time.time,
    replace_fn: Callable[[Path | str, Path | str], None] = os.replace,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Commit a validated single-file preview plan after re-checking owner permissions and baseline identity."""
    assert_mutating_profile_allowed(cfg, "workspace_patch_commit")
    clean_id = (preview_id or "").strip()
    if not _PREVIEW_ID_RE.match(clean_id):
        raise ValueError("INVALID_PREVIEW_ID [ABORTED_NO_WRITE]: Invalid preview_id format.")

    now = float(clock_fn())
    plans_dir = _plans_dir(cfg)
    plan_file = (plans_dir / f"{clean_id}.json").resolve()

    with workspace_write_lock(cfg):
        if not plan_file.is_file():
            raise KeyError(f"PREVIEW_NOT_FOUND [ABORTED_NO_WRITE]: Unknown or expired preview_id '{clean_id}'.")
        record = json.loads(plan_file.read_text(encoding="utf-8"))
        recovering = record.get("status") in ("COMMITTING", "RECOVERY_REQUIRED")
        try:
            project_root = _resolve_project_root(cfg, str(record.get("project_root", "")))
        except (OSError, ValueError) as exc:
            if recovering:
                rel = str((record.get("edits") or [{}])[0].get("rel_path", "unknown"))
                raise ValueError(client_error_text(ValueError(
                    f"RECOVERY_REQUIRED: rel_path={rel!r}; prior project unavailable: {client_error_text(exc)}. "
                    "Next: owner must restore project access; keep preview_id and retry the same commit."))) from exc
            raise

        if record.get("status") == "COMMITTED" and isinstance(record.get("commit_receipt"), dict):
            if now > float(record.get("expires_at", 0.0)):
                plan_file.unlink(missing_ok=True)
                raise ValueError(f"PREVIEW_EXPIRED [ABORTED_NO_WRITE]: Preview '{clean_id}' has expired.")
            return {**record["commit_receipt"], "idempotent_replay": True}

        if not recovering and now > float(record.get("expires_at", 0.0)):
            plan_file.unlink(missing_ok=True)
            raise ValueError(f"PREVIEW_EXPIRED [ABORTED_NO_WRITE]: Preview '{clean_id}' expired; call workspace_patch_preview again.")

        edits = record.get("edits") or []
        if len(edits) != 1:
            raise ValueError(
                f"MULTI_FILE_COMMIT_DISABLED [ABORTED_NO_WRITE]: Preview '{clean_id}' spans {len(edits)} files; "
                "Phase 3a only commits single-file previews. " + MULTI_FILE_NEXT_ACTION
            )

        ed = edits[0]
        rel_path = str(ed["rel_path"])
        try:
            target = fs_guard.resolve_guarded_path(cfg, rel_path, must_exist=True, base_root=project_root)
            if is_protected_secret_file(target) or is_protected_secret_file(rel_path):
                raise PermissionError("Access denied: protected credential or private-key file.")
            parent_context = fs_guard.pin_parent_directory(cfg, target, boundary_root=project_root)
            with parent_context as parent:
                if recovering and record.get("staged_name"):
                    parent.discard_staged(record["staged_name"])
                live_snap = fs_guard.read_verified_file_snapshot(
                    cfg, target, boundary_root=project_root,
                    max_bytes=workspace_fs.MAX_READ_FILE_BYTES, reject_hardlinks=True)
                expected_id = (int(ed["volume_serial"]), int(ed["file_index"]))
                if recovering:
                    if live_snap.sha256 == ed["candidate_sha256"]:
                        return _complete_commit(plans_dir, clean_id, record, now, replay=True)
                    if (live_snap.sha256 != ed["base_sha256"] or
                        (live_snap.identity.volume_serial, live_snap.identity.file_index) != expected_id):
                        raise ValueError("RECOVERY_REQUIRED: Target differs from both committed candidate and baseline.")
                def revalidate():
                    return verify_baseline(cfg, target, project_root,
                        expected_identity=expected_id, expected_sha256=ed["base_sha256"])
                revalidate()
                candidate_bytes = base64.b64decode(str(ed["candidate_b64"]).encode("ascii"), validate=True)
                if hashlib.sha256(candidate_bytes).hexdigest() != ed["candidate_sha256"]:
                    raise ValueError("CANDIDATE_CORRUPTED [ABORTED_NO_WRITE]: Candidate integrity check failed.")
                with parent.stage(candidate_bytes, ".mcp-commit-") as staged:
                    receipt = record.get("commit_receipt") or {
                        "preview_id": clean_id, "status": "COMMITTED", "idempotent_replay": False,
                        "project_root": project_root.name, "file_count": 1,
                        "files": [{"rel_path": rel_path, "old_sha256": ed["base_sha256"],
                            "new_sha256": ed["candidate_sha256"], "size_bytes": len(candidate_bytes),
                            **{key: ed[key] for key in ("start_line", "old_end_line", "new_end_line")}}],
                    }
                    record.update(status="COMMITTING", commit_receipt=receipt, staged_name=staged.name)
                    _save_plan_record(plans_dir, clean_id, record)  # durable intent BEFORE replace
                    _replace_with_bounded_retry(staged, target, rel_path,
                        replace_fn=lambda src, dst: parent.replace(src, dst, replace_fn),
                        sleep_fn=sleep_fn, before_replace=revalidate)
                return _complete_commit(plans_dir, clean_id, record, now, replay=False)
        except (OSError, ValueError) as exc:
            if recovering and "ABORTED_NO_WRITE" not in str(exc):
                raise ValueError(client_error_text(ValueError(
                    f"RECOVERY_REQUIRED: rel_path={rel_path!r}; {client_error_text(exc)}. "
                    "Next: workspace_read the target and compare its sha256 with the original preview; "
                    "keep preview_id, resolve access issues and retry the same commit. "
                    "If content differs, stop for owner reconciliation; do not overwrite or replay the patch."))) from exc
            raise


def _complete_commit(plans_dir, preview_id, record, now, *, replay):
    receipt = {**record["commit_receipt"], "idempotent_replay": replay}
    record.update(status="COMMITTED", committed_at=now,
                  expires_at=now + COMMITTED_RECEIPT_TTL_SEC, commit_receipt=receipt)
    record["edits"] = [{k: v for k, v in ed.items() if k != "candidate_b64"} for ed in record["edits"]]
    try:
        _save_plan_record(plans_dir, preview_id, record)
    except OSError:
        # Target is already committed. The durable COMMITTING record allows
        # replay to acknowledge the candidate without overwriting later edits.
        return {**receipt, "receipt_persisted": False,
                "next_action": f"Target file is already committed. Keep preview_id '{preview_id}' and retry "
                               "workspace_patch_commit with the same id to persist the receipt. Do not replay the original patch."}
    return {**receipt, "receipt_persisted": True}

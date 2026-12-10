"""Real filesystem/process protocol regressions; failure seams never mock success."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_phase3_patch_plan import _make_cfg
import fs_guard
import patch_plan
import workspace_fs


def prepare(tmp_path):
    cfg = _make_cfg(tmp_path)
    target = cfg.inbox_dir / "app" / "one.py"
    target.parent.mkdir()
    target.write_bytes(b"A = 1\n")
    prev = patch_plan.preview_patch_plan(cfg, project_path=str(target.parent), edits=[{
        "path": target.name, "expected_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "old_text": "A = 1", "new_text": "A = 2"}])
    return cfg, target, prev["preview_id"]


def test_direct_patch_detects_in_place_save_after_compute(tmp_path, monkeypatch):
    cfg, target, _ = prepare(tmp_path)
    compute = workspace_fs.compute_surgical_patch
    def concurrent_save(*args, **kwargs):
        result = compute(*args, **kwargs)
        target.write_bytes(b"A = 999\n")
        return result
    monkeypatch.setattr(workspace_fs, "compute_surgical_patch", concurrent_save)
    with pytest.raises(ValueError, match="SHA256_MISMATCH.*ABORTED_NO_WRITE"):
        workspace_fs.patch_text(cfg, str(target), hashlib.sha256(b"A = 1\n").hexdigest(), "A = 1", "A = 2")
    assert target.read_bytes() == b"A = 999\n"


def test_commit_detects_edit_between_snapshot_and_replace(tmp_path, monkeypatch):
    cfg, target, pid = prepare(tmp_path)
    read = fs_guard.read_verified_file_snapshot
    edited = False
    def concurrent_save(*args, **kwargs):
        nonlocal edited
        snap = read(*args, **kwargs)
        if not edited:
            edited = True
            target.write_bytes(b"A = 999\n")
        return snap
    monkeypatch.setattr(fs_guard, "read_verified_file_snapshot", concurrent_save)
    with pytest.raises(ValueError, match="SHA256_MISMATCH.*ABORTED_NO_WRITE"):
        patch_plan.commit_patch_plan(cfg, pid)
    assert target.read_bytes() == b"A = 999\n"


def test_retry_rechecks_in_place_save(tmp_path):
    cfg, target, pid = prepare(tmp_path)
    calls = []
    def locked_then_changed(src, dst, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            target.write_bytes(b"A = 999\n")
            exc = PermissionError("busy")
            exc.winerror = 32
            raise exc
        os.replace(src, dst, **kwargs)
    with pytest.raises(ValueError, match="SHA256_MISMATCH.*ABORTED_NO_WRITE"):
        patch_plan.commit_patch_plan(cfg, pid, replace_fn=locked_then_changed, sleep_fn=lambda _: None)
    assert len(calls) == 1
    assert target.read_bytes() == b"A = 999\n"


def test_receipt_failure_after_replace_is_recoverable(tmp_path, monkeypatch):
    cfg, target, pid = prepare(tmp_path)
    save = patch_plan._save_plan_record
    def disk_full(plans, key, record):
        if record["status"] == "COMMITTED":
            raise OSError("disk full")
        save(plans, key, record)
    monkeypatch.setattr(patch_plan, "_save_plan_record", disk_full)
    res = patch_plan.commit_patch_plan(cfg, pid)
    assert res["status"] == "COMMITTED"
    assert res["receipt_persisted"] is False
    assert 'workspace_patch_commit' in res['next_action'] and pid in res['next_action']
    assert 'Do not replay' in res['next_action']
    assert target.read_bytes() == b"A = 2\n"
    record = json.loads((cfg.data_dir / "patch_plans" / f"{pid}.json").read_text())
    assert record["status"] == "COMMITTING"
    monkeypatch.setattr(patch_plan, "_save_plan_record", save)
    replay = patch_plan.commit_patch_plan(cfg, pid)
    assert replay["idempotent_replay"] is True
    assert replay["status"] == "COMMITTED"


@pytest.mark.parametrize("external", [False, True])
def test_recover_crash_before_replace(tmp_path, external):
    cfg, target, pid = prepare(tmp_path)
    def crash(*args, **kwargs):
        raise SystemExit("simulated process death")
    with pytest.raises(SystemExit):
        patch_plan.commit_patch_plan(cfg, pid, replace_fn=crash)
    record = json.loads((cfg.data_dir / "patch_plans" / f"{pid}.json").read_text())
    assert record["status"] == "COMMITTING"
    if external:
        target.write_bytes(b"A = 999\n")
        with pytest.raises(ValueError, match="RECOVERY_REQUIRED"):
            patch_plan.commit_patch_plan(cfg, pid)
        assert target.read_bytes() == b"A = 999\n"
    else:
        assert patch_plan.commit_patch_plan(cfg, pid)["status"] == "COMMITTED"
        assert target.read_bytes() == b"A = 2\n"


def test_parent_pin_blocks_windows_ancestor_rename(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows no-delete-sharing handle contract")
    cfg, target, _ = prepare(tmp_path)
    with fs_guard.pin_parent_directory(cfg, target, boundary_root=cfg.inbox_dir):
        for path in (target.parent, cfg.inbox_dir):
            with pytest.raises(OSError):
                path.rename(path.with_name(path.name + "-moved"))
    moved = target.parent.with_name("renamed")
    target.parent.rename(moved)
    moved.rename(target.parent)


def test_direct_writer_obeys_real_cross_process_lock(tmp_path):
    from write_lock import workspace_write_lock
    cfg, target, _ = prepare(tmp_path)
    code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from config import WorkspaceConfig
import workspace_fs
cfg = WorkspaceConfig(**{k: Path(v) if k not in ('exec_mode', 'exec_profile') else v
                          for k,v in json.loads(sys.argv[2]).items()})
print('ready', flush=True)
workspace_fs.patch_text(cfg, sys.argv[3], sys.argv[4], 'A = 1', 'A = 3')
"""
    payload = json.dumps({k: str(v) for k,v in asdict(cfg).items()})
    with workspace_write_lock(cfg):
        proc = subprocess.Popen([sys.executable, "-c", code, str(Path(__file__).parents[1]), payload,
                                 str(target), hashlib.sha256(b"A = 1\n").hexdigest()],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            assert proc.stdout.readline().strip() == "ready"
            with pytest.raises(subprocess.TimeoutExpired):
                proc.wait(timeout=.3)
            assert target.read_bytes() == b"A = 1\n"
        except BaseException:
            proc.kill()
            proc.communicate(timeout=5)
            raise
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 0, err
    assert target.read_bytes() == b"A = 3\n"


@pytest.mark.parametrize("cut", ["before", "after"])
def test_process_death_releases_lock_and_recovers_durable_intent(tmp_path, cut):
    cfg, target, pid = prepare(tmp_path)
    code = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from config import WorkspaceConfig
import patch_plan
cfg = WorkspaceConfig(**{k: Path(v) if k not in ('exec_mode', 'exec_profile') else v
                          for k,v in json.loads(sys.argv[2]).items()})
def die(src, dst, **kwargs):
    if sys.argv[4] == 'after': os.replace(src, dst, **kwargs)
    os._exit(71)
patch_plan.commit_patch_plan(cfg, sys.argv[3], replace_fn=die)
"""
    payload = json.dumps({k: str(v) for k,v in asdict(cfg).items()})
    child = subprocess.run([sys.executable, "-c", code, str(Path(__file__).parents[1]), payload, pid, cut],
                           capture_output=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert child.returncode == 71, child.stderr.decode(errors="replace")
    record = json.loads((cfg.data_dir / "patch_plans" / f"{pid}.json").read_text())
    assert record["status"] == "COMMITTING"
    assert target.read_bytes() == (b"A = 1\n" if cut == "before" else b"A = 2\n")
    # Unresolved intents survive the preview TTL, and OS death releases the lock.
    recovered = patch_plan.commit_patch_plan(cfg, pid, clock_fn=lambda: record["expires_at"] + 10)
    assert recovered["status"] == "COMMITTED"
    assert recovered["idempotent_replay"] == (cut == "after")
    assert target.read_bytes() == b"A = 2\n"
    assert list(target.parent.glob(".mcp-commit-*")) == []


def test_two_processes_appending_new_file_preserve_both_writes(tmp_path):
    from write_lock import workspace_write_lock
    cfg, target, _ = prepare(tmp_path)
    target = target.with_name("new.txt")
    code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from config import WorkspaceConfig
import workspace_fs
cfg = WorkspaceConfig(**{k: Path(v) if k not in ('exec_mode', 'exec_profile') else v
                          for k,v in json.loads(sys.argv[2]).items()})
print('ready', flush=True)
workspace_fs.write_text(cfg, sys.argv[3], sys.argv[4], mode='append')
"""
    payload = json.dumps({k: str(v) for k,v in asdict(cfg).items()})
    children = []
    try:
        with workspace_write_lock(cfg):
            for value in ("A", "B"):
                children.append(subprocess.Popen([sys.executable, "-c", code, str(Path(__file__).parents[1]),
                    payload, str(target), value], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
            for proc in children:
                assert proc.stdout.readline().strip() == "ready"
                with pytest.raises(subprocess.TimeoutExpired):
                    proc.wait(timeout=.3)
            assert not target.exists()
        for proc in children:
            out, err = proc.communicate(timeout=10)
            assert proc.returncode == 0, err
        assert target.read_text() in ("AB", "BA")
    finally:
        for proc in children:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)


def test_posix_stage_replace_uses_pinned_dir_fd(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX dir_fd contract; Windows tests no-delete handles")
    cfg, target, _ = prepare(tmp_path)
    original = target.parent
    moved = original.with_name("moved")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / target.name).write_bytes(b"OUTSIDE\n")
    with fs_guard.pin_parent_directory(cfg, target, boundary_root=cfg.inbox_dir) as parent:
        original.rename(moved)
        original.symlink_to(outside, target_is_directory=True)
        try:
            with parent.stage(b"PINNED\n", ".mcp-write-") as staged:
                parent.replace(staged, target)
            assert (moved / target.name).read_bytes() == b"PINNED\n"
            assert (outside / target.name).read_bytes() == b"OUTSIDE\n"
        finally:
            original.unlink()
            moved.rename(original)

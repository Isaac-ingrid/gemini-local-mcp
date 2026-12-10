"""Phase 1 foundation hardening tests (B-1, B-2, B-3, exec_profile, and Schema budget)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import command_runner
import fs_guard
import server as mcp_server_mod
import task_board
import workspace_fs
from config import WorkspaceConfig, ensure_layout, get_effective_exec_profile


def _make_cfg(tmp_path: Path, *, exec_profile: str = "standard") -> WorkspaceConfig:
    repo_root = tmp_path / "repo"
    cfg = WorkspaceConfig(
        repo_root=repo_root,
        workspace_root=repo_root / "workspace",
        data_dir=repo_root / "data",
        db_path=repo_root / "data" / "tasks.db",
        inbox_dir=repo_root / "workspace" / "inbox",
        tasks_dir=repo_root / "workspace" / "tasks",
        artifacts_dir=repo_root / "workspace" / "artifacts",
        schedules_dir=repo_root / "workspace" / "schedules",
        exec_mode="workspace_only",
        exec_profile=exec_profile,
    )
    ensure_layout(cfg)
    task_board.init_db(cfg)
    return cfg


def test_b1_patch_preserves_untouched_mixed_newlines_bom_and_encoding_conflict(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)

    # 1. Mixed CRLF (header) + LF (body): patching LF region must NOT rewrite CRLF header bytes
    mixed_raw = b"header1\r\nheader2\r\nbody_a\nbody_target\nbody_c\n"
    mixed_file = cfg.inbox_dir / "mixed.py"
    mixed_file.write_bytes(mixed_raw)
    sha0 = hashlib.sha256(mixed_raw).hexdigest()

    res = workspace_fs.patch_text(
        cfg,
        "inbox/mixed.py",
        expected_sha256=sha0,
        old_text="body_a\nbody_target",
        new_text="body_a\nbody_replaced\nbody_extra",
    )
    after_raw = mixed_file.read_bytes()
    expected_raw = b"header1\r\nheader2\r\nbody_a\nbody_replaced\nbody_extra\nbody_c\n"
    assert after_raw == expected_raw
    assert res["new_sha256"] == hashlib.sha256(expected_raw).hexdigest()

    # 2. Patching across a region that internally mixes CRLF and LF must reject with MIXED_NEWLINE_CONFLICT
    with pytest.raises(ValueError, match="MIXED_NEWLINE_CONFLICT"):
        workspace_fs.patch_text(
            cfg,
            "inbox/mixed.py",
            expected_sha256=res["new_sha256"],
            old_text="header2\nbody_a\nbody_replaced",
            new_text="merged_line1\nmerged_line2",
        )
    assert mixed_file.read_bytes() == expected_raw

    # 3. UTF-8 with BOM: read_text detects utf-8-sig without leading \ufeff and patch preserves exact single BOM
    bom_raw = b"\xef\xbb\xbfalpha = 1\r\nbeta = 2\r\n"
    bom_file = cfg.inbox_dir / "bom.py"
    bom_file.write_bytes(bom_raw)
    read_bom = workspace_fs.read_text(cfg, "inbox/bom.py")
    assert read_bom["encoding"] == "utf-8-sig"
    assert not read_bom["content"].startswith("\ufeff")

    workspace_fs.patch_text(
        cfg,
        "inbox/bom.py",
        expected_sha256=read_bom["sha256"],
        old_text="beta = 2",
        new_text="beta = 200\ngamma = 300",
    )
    assert bom_file.read_bytes() == b"\xef\xbb\xbfalpha = 1\r\nbeta = 200\r\ngamma = 300\r\n"

    # 4. CP936/GBK: valid GBK edit preserves CP936 bytes; unencodable emoji raises ENCODING_CONFLICT (zero silent UTF-8 fallback)
    cp936_raw = "# -*- coding: gbk -*-\r\n标题 = '中文测试'\r\n计数 = 1\r\n".encode("cp936")
    cp936_file = cfg.inbox_dir / "legacy_gbk.py"
    cp936_file.write_bytes(cp936_raw)
    read_gbk = workspace_fs.read_text(cfg, "inbox/legacy_gbk.py")
    assert read_gbk["encoding"] == "cp936"

    with pytest.raises(ValueError, match="ENCODING_CONFLICT"):
        workspace_fs.patch_text(
            cfg,
            "inbox/legacy_gbk.py",
            expected_sha256=read_gbk["sha256"],
            old_text="计数 = 1",
            new_text="计数 = '🚀'",
        )
    assert cp936_file.read_bytes() == cp936_raw

    ok_gbk = workspace_fs.patch_text(
        cfg,
        "inbox/legacy_gbk.py",
        expected_sha256=read_gbk["sha256"],
        old_text="计数 = 1",
        new_text="计数 = 2",
    )
    expected_gbk = "# -*- coding: gbk -*-\r\n标题 = '中文测试'\r\n计数 = 2\r\n".encode("cp936")
    assert cp936_file.read_bytes() == expected_gbk
    assert ok_gbk["new_sha256"] == hashlib.sha256(expected_gbk).hexdigest()


def test_b2_create_suspended_job_object_binding_and_blocked_data_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path)

    # 1. Normal suspended spawn -> job assign -> resume executes cleanly
    ok_run = command_runner.start_or_run(
        cfg,
        command="print('suspended-job-ok')",
        shell="python",
        timeout_sec=15,
    )
    assert ok_run["status"] == "completed"
    assert "suspended-job-ok" in ok_run["output_tail"]

    # 2. If Job Object binding fails while suspended, child is terminated BEFORE running a single Python statement
    if os.name == "nt":
        marker = cfg.inbox_dir / "must_never_exist.txt"
        monkeypatch.setattr(command_runner.WindowsJobObject, "assign_pid", lambda self, pid: False)
        with pytest.raises(RuntimeError, match="Job Object"):
            command_runner.start_or_run(
                cfg,
                command=f"from pathlib import Path; Path(r'{marker}').write_text('escaped')",
                shell="python",
                timeout_sec=15,
            )
        assert not marker.exists()

    # 3. Direct shell references to runtime.json and swarm_config.json are blocked
    for forbidden_name in ("runtime.json", "swarm_config.json"):
        with pytest.raises(PermissionError, match="protected workspace data"):
            command_runner.validate_command(f"Get-Content {forbidden_name}", "powershell")


def test_b3_fs_guard_ads_devices_ancestors_junction_base_root_and_hardlinks(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)

    # 1. ADS, device prefixes, reserved device names, and trailing dot/space (.env.) must all be rejected
    (cfg.inbox_dir / "clean.txt").write_text("hello", encoding="utf-8")
    (cfg.inbox_dir / ".env").write_text("SECRET=1", encoding="utf-8")
    for bad_path in (
        "inbox/clean.txt:hidden_stream",
        "inbox/CON.txt",
        "inbox/NUL",
        "inbox/COM1.log",
        "inbox/LPT1",
        "inbox/.env.",
        "inbox/clean.txt ",
        "C:inbox/clean.txt",
        "D:relative.py",
        "C:",
        r"\\.\NUL",
        r"\\?\C:\Windows\win.ini",
        r"\\localhost\c$\Windows\win.ini",
    ):
        with pytest.raises(PermissionError):
            workspace_fs.resolve_workspace_path(cfg, bad_path)

    # 2. Explicit base_root locks resolution strictly to that project directory (blocks sibling escape under same allowlisted root)
    allow_parent = (tmp_path / "projects_root").resolve()
    proj_a = allow_parent / "proj_a"
    proj_b = allow_parent / "proj_b"
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    (proj_a / "a.txt").write_text("from-a", encoding="utf-8")
    (proj_b / "b.txt").write_text("from-b", encoding="utf-8")
    cfg.allowed_roots_file.write_text(
        json.dumps({"roots": {"projects": str(allow_parent)}}),
        encoding="utf-8",
    )

    ok_a = workspace_fs.resolve_workspace_path(cfg, "a.txt", must_exist=True, base_root=proj_a)
    assert ok_a == (proj_a / "a.txt").resolve()
    with pytest.raises(PermissionError, match="Access denied"):
        workspace_fs.resolve_workspace_path(cfg, "../proj_b/b.txt", base_root=proj_a)
    with pytest.raises(PermissionError, match="Access denied"):
        workspace_fs.resolve_workspace_path(cfg, str(proj_b / "b.txt"), base_root=proj_a)

    # 3. Directory Junction ancestor traversal must be blocked (mklink /J works without admin on Windows)
    if os.name == "nt":
        outside_target = tmp_path / "outside_junc_target"
        outside_target.mkdir()
        (outside_target / "secret.txt").write_text("escaped", encoding="utf-8")

        inside_target = cfg.inbox_dir / "real_sub"
        inside_target.mkdir()
        (inside_target / "note.txt").write_text("inside", encoding="utf-8")

        junc_out = cfg.inbox_dir / "junc_outside"
        junc_in = cfg.inbox_dir / "junc_inside"
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        rc1 = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(junc_out), str(outside_target)],
            capture_output=True,
            creationflags=creation_flags,
        ).returncode
        rc2 = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(junc_in), str(inside_target)],
            capture_output=True,
            creationflags=creation_flags,
        ).returncode
        try:
            if rc1 != 0 or rc2 != 0:
                pytest.skip(f"Windows Junction creation unsupported (exit codes {rc1}, {rc2})")
            if rc1 == 0:
                with pytest.raises(PermissionError, match="symbolic link or reparse point"):
                    workspace_fs.read_text(cfg, "inbox/junc_outside/secret.txt")
                with pytest.raises(PermissionError, match="symbolic link or reparse point"):
                    workspace_fs.write_text(cfg, "inbox/junc_outside/pwn.txt", "x")
            if rc2 == 0:
                # Even an intra-workspace directory junction ancestor must be blocked on direct path access
                with pytest.raises(PermissionError, match="symbolic link or reparse point"):
                    workspace_fs.read_text(cfg, "inbox/junc_inside/note.txt")
                with pytest.raises(PermissionError, match="symbolic link or reparse point"):
                    workspace_fs.patch_text(cfg, "inbox/junc_inside/note.txt", "0" * 64, "inside", "x")
                # Directory listing and search must skip reparse directories rather than traversing them
                listed = workspace_fs.list_entries(cfg, "inbox", recursive=True)
                listed_paths = [e["path"] for e in listed["entries"]]
                assert "inbox/real_sub/note.txt" in listed_paths
                assert not any("junc_inside" in p or "junc_outside" in p for p in listed_paths)
        finally:
            for jp in (junc_out, junc_in):
                if os.path.lexists(jp):
                    subprocess.run(["cmd.exe", "/c", "rmdir", str(jp)], capture_output=True, creationflags=creation_flags)

    # 4. Handle identity & multi-hardlink modification guard (nlink > 1 rejected on patch/overwrite)
    primary = cfg.inbox_dir / "primary.txt"
    primary.write_text("original-v1\n", encoding="utf-8")
    snap1 = fs_guard.read_verified_file_snapshot(
        cfg, primary, boundary_root=cfg.workspace_root, max_bytes=1024
    )
    assert snap1.identity.nlink == 1

    hardlink_alias = cfg.inbox_dir / "alias_hardlink.txt"
    os.link(primary, hardlink_alias)
    try:
        if os.name == "nt":
            snap2 = fs_guard.read_verified_file_snapshot(
                cfg, hardlink_alias, boundary_root=cfg.workspace_root, max_bytes=1024
            )
            assert snap2.identity.nlink == 2
            assert (snap2.identity.volume_serial, snap2.identity.file_index) == (
                snap1.identity.volume_serial, snap1.identity.file_index,
            )
        else:
            with pytest.raises(PermissionError, match="PROTECTED_HARDLINK_ALIAS"):
                fs_guard.read_verified_file_snapshot(
                    cfg, hardlink_alias, boundary_root=cfg.workspace_root, max_bytes=1024
                )
        with pytest.raises(PermissionError, match="HARDLINK_TARGET_REJECTED"):
            workspace_fs.patch_text(
                cfg,
                "inbox/primary.txt",
                expected_sha256=snap1.sha256,
                old_text="original-v1",
                new_text="mutated",
            )
        with pytest.raises(PermissionError, match="HARDLINK_TARGET_REJECTED"):
            workspace_fs.write_text(cfg, "inbox/primary.txt", "overwritten")
        # write_text_batch must reject hardlinked 2nd file UPFRONT with zero partial write of 1st file
        with pytest.raises(PermissionError, match="HARDLINK_TARGET_REJECTED"):
            workspace_fs.write_text_batch(
                cfg,
                files=[
                    {"path": "inbox/batch_must_not_exist.txt", "content": "partial"},
                    {"path": "inbox/primary.txt", "content": "overwritten"},
                ],
            )
        assert not (cfg.inbox_dir / "batch_must_not_exist.txt").exists()
        assert primary.read_text(encoding="utf-8") == "original-v1\n"
    finally:
        if hardlink_alias.exists():
            hardlink_alias.unlink()


def test_exec_profile_read_only_and_tools_list_schema_budget(tmp_path: Path) -> None:
    # 1. Standard profile: 32 tools, strict Gemini Web Schema compliance + byte budget ceiling
    std_cfg = _make_cfg(tmp_path / "std", exec_profile="standard")
    std_mcp = MCPServer(name="test-std")
    mcp_server_mod.register_workspace_capabilities(
        std_mcp, std_cfg, include_scheduler_and_notify=True, remote_mode=True
    )

    # 2. Read-only profile via runtime.json: hides all write/delete/command/schedule/task-mutation tools
    ro_cfg = _make_cfg(tmp_path / "ro", exec_profile="standard")
    ro_cfg.runtime_config_file.write_text(
        json.dumps({"exec_profile": "read_only"}), encoding="utf-8"
    )
    assert get_effective_exec_profile(ro_cfg) == "read_only"

    ro_mcp = MCPServer(name="test-ro")
    mcp_server_mod.register_workspace_capabilities(
        ro_mcp, ro_cfg, include_scheduler_and_notify=True, remote_mode=True
    )

    async def _inspect() -> None:
        std_tools = await std_mcp.list_tools()
        assert len(std_tools) == 35
        std_dumped = [t.model_dump(by_alias=True, exclude_none=True) for t in std_tools]
        std_serialized = json.dumps(std_dumped, ensure_ascii=False).encode("utf-8")
        # Baseline budget gate for tools/list serialized declarations (< 36 KiB)
        assert len(std_serialized) < 36 * 1024

        for dumped in std_dumped:
            assert "outputSchema" not in dumped
            schema_str = json.dumps(dumped.get("inputSchema", {}))
            for forbidden_tok in ("anyOf", "$defs", "$ref", '"null"'):
                assert forbidden_tok not in schema_str, f"{forbidden_tok} found in {dumped['name']}"

        ro_tools = await ro_mcp.list_tools()
        ro_names = {t.name for t in ro_tools}
        expected_ro_names = {
            "workspace_roots",
            "workspace_brief",
            "workspace_code_pack",
            "workspace_list",
            "workspace_read",
            "workspace_read_batch",
            "workspace_search",
            "git_read",
            "skill_list",
            "skill_load",
            "spec_status",
            "task_list",
            "task_get",
            "run_status",
        }
        assert ro_names == expected_ro_names
        for t in ro_tools:
            dumped = t.model_dump(by_alias=True, exclude_none=True)
            assert dumped["annotations"]["readOnlyHint"] is True
            assert dumped["annotations"]["destructiveHint"] is False

        # 3. Live dynamic switch of runtime.json to read_only blocks already-registered mutating tools immediately
        std_cfg.runtime_config_file.write_text(
            json.dumps({"exec_profile": "read_only"}), encoding="utf-8"
        )
        with pytest.raises(ToolError, match="EXEC_PROFILE_READ_ONLY"):
            await std_mcp.call_tool("workspace_write", {"path": "inbox/x.txt", "content": "nope"})
        with pytest.raises(ToolError, match="EXEC_PROFILE_READ_ONLY"):
            await std_mcp.call_tool("run_command_task", {"command": "print(1)", "shell": "python"})

        overview_contents = list(await ro_mcp.read_resource("workspace://overview"))
        overview_json = json.loads(overview_contents[0].content)
        assert overview_json["exec_profile"] == "read_only"
        assert overview_json["schedules"]["disabled"] is True

    asyncio.run(_inspect())

    # Direct Python-layer calls & schedule_daemon must also enforce EXEC_PROFILE_READ_ONLY defense-in-depth
    import schedule_daemon
    import scheduler
    import spec_handoff

    with pytest.raises(PermissionError, match="EXEC_PROFILE_READ_ONLY"):
        workspace_fs.write_text(ro_cfg, "inbox/blocked.txt", "x")
    with pytest.raises(PermissionError, match="EXEC_PROFILE_READ_ONLY"):
        command_runner.start_or_run(ro_cfg, command="print(1)", shell="python")
    with pytest.raises(PermissionError, match="EXEC_PROFILE_READ_ONLY"):
        task_board.create_task(ro_cfg, title="Blocked", goal="Blocked")
    with pytest.raises(PermissionError, match="EXEC_PROFILE_READ_ONLY"):
        spec_handoff.write_spec_handoff(ro_cfg, title="Blocked", target_repo=str(ro_cfg.inbox_dir), content="x", notify=False)
    with pytest.raises(PermissionError, match="EXEC_PROFILE_READ_ONLY"):
        scheduler.create_scheduled_task(
            ro_cfg, name="blocked_job", mode="command", payload="Write-Output 1",
            trigger_type="daily", trigger_spec="12:00", register_windows_scheduler=False,
        )
    assert schedule_daemon.run_once_tick(ro_cfg) == []

"""Phase 3 tests for workspace_patch_preview, single-file workspace_patch_commit, inline Schema, and compile checks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SERVER_DIR = REPO_ROOT / "mcp_server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import patch_plan
import server as mcp_server_mod
import task_board
import workspace_fs
from config import WorkspaceConfig, ensure_layout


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


def test_inline_schema_single_file_preview_commit_and_idempotent_replay(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    proj = cfg.inbox_dir / "demo_app"
    (proj / "src").mkdir(parents=True)

    # Mixed CRLF header + LF body Python file to prove preview/commit preserves exact untouched bytes
    orig_bytes = b"# header\r\nVERSION = 1\r\ndef compute(x: int) -> int:\n    return x + 1\n"
    target_file = proj / "src" / "calc.py"
    target_file.write_bytes(orig_bytes)
    sha0 = hashlib.sha256(orig_bytes).hexdigest()

    mcp = MCPServer(name="phase3-test")
    mcp_server_mod.register_workspace_capabilities(mcp, cfg, remote_mode=True)

    async def _run() -> None:
        tools = {t.name: t.model_dump(by_alias=True, exclude_none=True) for t in await mcp.list_tools()}
        assert "workspace_patch_preview" in tools
        assert "workspace_patch_commit" in tools

        prev_tool = tools["workspace_patch_preview"]
        comm_tool = tools["workspace_patch_commit"]
        assert prev_tool["annotations"]["readOnlyHint"] is False
        assert prev_tool["annotations"]["destructiveHint"] is False
        assert comm_tool["annotations"]["readOnlyHint"] is False
        assert comm_tool["annotations"]["destructiveHint"] is True

        for dumped in (prev_tool, comm_tool):
            assert "outputSchema" not in dumped
            raw_schema = json.dumps(dumped["inputSchema"])
            for forbidden in ("anyOf", "$defs", "$ref", '"null"'):
                assert forbidden not in raw_schema

        items_schema = prev_tool["inputSchema"]["properties"]["edits"]["items"]
        assert items_schema["type"] == "object"
        assert items_schema["additionalProperties"] is False
        assert set(items_schema["required"]) == {"path", "expected_sha256", "old_text", "new_text"}

        # Extra unknown top-level args (e.g. allowed_paths, dry_run=True) and missing required 'edits' MUST fail validation
        with pytest.raises(ToolError):
            await mcp.call_tool("workspace_patch_preview", {"project_path": str(proj)})
        with pytest.raises(ToolError):
            await mcp.call_tool(
                "workspace_patch_preview",
                {
                    "project_path": str(proj),
                    "edits": [{"path": "src/calc.py", "expected_sha256": sha0, "old_text": "VERSION = 1", "new_text": "VERSION = 2"}],
                    "allowed_paths": ["other/"],
                },
            )

        # 1. Preview stages in memory and does NOT modify target file on disk
        p_res = await mcp.call_tool(
            "workspace_patch_preview",
            {
                "project_path": str(proj),
                "edits": [
                    {
                        "path": "src/calc.py",
                        "expected_sha256": sha0,
                        "old_text": "def compute(x: int) -> int:\n    return x + 1",
                        "new_text": "def compute(x: int) -> int:\n    return x * 2",
                    }
                ],
            },
        )
        p_data = json.loads(p_res.content[0].text)
        assert p_data["status"] == "PREVIEW_READY"
        assert p_data["committable"] is True
        assert p_data["commit_mode"] == "single_file_direct"
        assert "+    return x * 2" in p_data["files"][0]["diff"]
        assert target_file.read_bytes() == orig_bytes

        # Unknown top-level argument dry_run=True on commit MUST be rejected without writing to disk
        with pytest.raises(ToolError):
            await mcp.call_tool(
                "workspace_patch_commit",
                {"preview_id": p_data["preview_id"], "dry_run": True},
            )
        assert target_file.read_bytes() == orig_bytes

        #Stored plan inside data/patch_plans must be unreachable from workspace_read
        with pytest.raises(ToolError, match="Access denied"):
            await mcp.call_tool(
                "workspace_read",
                {"path": str(cfg.data_dir / "patch_plans" / f"{p_data['preview_id']}.json")},
            )

        # 2. Commit writes exact local-newline-preserved bytes once
        c_res = await mcp.call_tool("workspace_patch_commit", {"preview_id": p_data["preview_id"]})
        c_data = json.loads(c_res.content[0].text)
        assert c_data["status"] == "COMMITTED"
        assert c_data["idempotent_replay"] is False
        expected_bytes = b"# header\r\nVERSION = 1\r\ndef compute(x: int) -> int:\n    return x * 2\n"
        assert target_file.read_bytes() == expected_bytes
        assert c_data["files"][0]["new_sha256"] == hashlib.sha256(expected_bytes).hexdigest()

        # 3. Repeating workspace_patch_commit on an already-COMMITTED preview_id returns original receipt without re-writing
        later_bytes = expected_bytes + b"# user local edit\n"
        target_file.write_bytes(later_bytes)
        replay_res = await mcp.call_tool("workspace_patch_commit", {"preview_id": p_data["preview_id"]})
        replay_data = json.loads(replay_res.content[0].text)
        assert replay_data["status"] == "COMMITTED"
        assert replay_data["idempotent_replay"] is True
        assert replay_data["files"][0]["new_sha256"] == c_data["files"][0]["new_sha256"]
        assert target_file.read_bytes() == later_bytes

    asyncio.run(_run())


def test_duplicate_physical_file_hardlinks_and_strict_edit_schema_guards(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    proj = cfg.inbox_dir / "guard_proj"
    (proj / "src").mkdir(parents=True)
    f_a = proj / "src" / "alpha.py"
    raw_a = b"X = 1\nY = 2\n"
    f_a.write_bytes(raw_a)
    sha_a = hashlib.sha256(raw_a).hexdigest()

    # 1. Duplicate physical file via identical path, ./ dot segment, and NTFS case variant
    duplicate_variants = ["src/alpha.py", "./src/alpha.py"]
    if os.name == "nt":
        duplicate_variants.append("src/ALPHA.PY")

    for dup_path in duplicate_variants:
        with pytest.raises(ValueError, match="DUPLICATE_PHYSICAL_FILE"):
            patch_plan.preview_patch_plan(
                cfg,
                project_path=str(proj),
                edits=[
                    {"path": "src/alpha.py", "expected_sha256": sha_a, "old_text": "X = 1", "new_text": "X = 10"},
                    {"path": dup_path, "expected_sha256": sha_a, "old_text": "Y = 2", "new_text": "Y = 20"},
                ],
            )

    # 2. Hardlinked target (nlink > 1) rejected upfront in preview
    hl_alias = proj / "src" / "alpha_link.py"
    os.link(f_a, hl_alias)
    try:
        with pytest.raises(PermissionError, match="HARDLINK_TARGET_REJECTED"):
            patch_plan.preview_patch_plan(
                cfg,
                project_path=str(proj),
                edits=[{"path": "src/alpha.py", "expected_sha256": sha_a, "old_text": "X = 1", "new_text": "X = 9"}],
            )
    finally:
        hl_alias.unlink(missing_ok=True)

    # 3. Extra unknown keys, missing keys, non-string types, bad SHA-256 format, and non-relative paths rejected
    with pytest.raises(ValueError, match="INVALID_EDIT_SCHEMA"):
        patch_plan.preview_patch_plan(
            cfg,
            project_path=str(proj),
            edits=[
                {
                    "path": "src/alpha.py",
                    "expected_sha256": sha_a,
                    "old_text": "X = 1",
                    "new_text": "X = 2",
                    "start_anchor": "forbidden",
                }
            ],
        )
    with pytest.raises(ValueError, match="INVALID_SHA256_FORMAT"):
        patch_plan.preview_patch_plan(
            cfg,
            project_path=str(proj),
            edits=[{"path": "src/alpha.py", "expected_sha256": "not-hex", "old_text": "X = 1", "new_text": "X = 2"}],
        )
    with pytest.raises(PermissionError, match="REL_PATH_MUST_BE_RELATIVE"):
        patch_plan.preview_patch_plan(
            cfg,
            project_path=str(proj),
            edits=[{"path": str(f_a), "expected_sha256": sha_a, "old_text": "X = 1", "new_text": "X = 2"}],
        )
    with pytest.raises(PermissionError, match="DRIVE_RELATIVE_PATH_BLOCKED"):
        patch_plan.preview_patch_plan(
            cfg,
            project_path=str(proj),
            edits=[{"path": "C:src/alpha.py", "expected_sha256": sha_a, "old_text": "X = 1", "new_text": "X = 2"}],
        )
    assert f_a.read_bytes() == raw_a


def test_python_compile_and_json_syntax_precheck_zero_disk_writes(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    proj = cfg.inbox_dir / "syntax_proj"
    proj.mkdir(parents=True)

    py_good = b"def ok_fn(a: int) -> int:\n    return a + 1\n"
    py_second = b"VALUE = 10\n"
    json_good = b'{\n  "enabled": true\n}\n'
    cp936_py = "# -*- coding: gbk -*-\r\n名称 = '中文'\r\n结果 = 1\r\n".encode("cp936")

    (proj / "first.py").write_bytes(py_good)
    (proj / "second.py").write_bytes(py_second)
    (proj / "config.json").write_bytes(json_good)
    (proj / "gbk_mod.py").write_bytes(cp936_py)

    sha_first = hashlib.sha256(py_good).hexdigest()
    sha_second = hashlib.sha256(py_second).hexdigest()
    sha_json = hashlib.sha256(json_good).hexdigest()
    sha_gbk = hashlib.sha256(cp936_py).hexdigest()

    # 1. Multi-file preview where file 1 is valid but file 2 has top-level 'return' (caught by compile()) -> zero plans/writes
    for bad_py_snippet in ("def broken(:\n    pass", "return 42"):
        with pytest.raises(ValueError, match="SYNTAX_ERROR"):
            patch_plan.preview_patch_plan(
                cfg,
                project_path=str(proj),
                edits=[
                    {
                        "path": "first.py",
                        "expected_sha256": sha_first,
                        "old_text": "return a + 1",
                        "new_text": "return a + 2",
                    },
                    {
                        "path": "second.py",
                        "expected_sha256": sha_second,
                        "old_text": "VALUE = 10",
                        "new_text": bad_py_snippet,
                    },
                ],
            )
    assert (proj / "first.py").read_bytes() == py_good
    assert (proj / "second.py").read_bytes() == py_second

    # 2. Direct single-file workspace_patch also blocks broken Python & broken JSON with zero disk writes
    with pytest.raises(ValueError, match="SYNTAX_ERROR"):
        workspace_fs.patch_text(
            cfg,
            str(proj / "first.py"),
            expected_sha256=sha_first,
            old_text="return a + 1",
            new_text="await invalid_outside_async()",
        )
    assert (proj / "first.py").read_bytes() == py_good

    with pytest.raises(ValueError, match="SYNTAX_ERROR"):
        patch_plan.preview_patch_plan(
            cfg,
            project_path=str(proj),
            edits=[
                {
                    "path": "config.json",
                    "expected_sha256": sha_json,
                    "old_text": '"enabled": true',
                    "new_text": '"enabled": true,',
                }
            ],
        )
    assert (proj / "config.json").read_bytes() == json_good

    # 3. Valid CP936 Python file with PEP 263 header compiles and commits cleanly
    gbk_prev = patch_plan.preview_patch_plan(
        cfg,
        project_path=str(proj),
        edits=[{"path": "gbk_mod.py", "expected_sha256": sha_gbk, "old_text": "结果 = 1", "new_text": "结果 = 99"}],
    )
    gbk_comm = patch_plan.commit_patch_plan(cfg, gbk_prev["preview_id"])
    assert gbk_comm["status"] == "COMMITTED"
    assert (proj / "gbk_mod.py").read_bytes() == "# -*- coding: gbk -*-\r\n名称 = '中文'\r\n结果 = 99\r\n".encode("cp936")

    # 4. Two-step chained patch_text_batch can disable intermediate check_syntax=False and enforce check_syntax=True on final hunk
    broken_py = proj / "repair_me.py"
    broken_raw = b"def f(\n    x\n\nreturn 0\n"
    broken_py.write_bytes(broken_raw)
    sha_broken = hashlib.sha256(broken_raw).hexdigest()
    repaired = workspace_fs.patch_text_batch(
        cfg,
        patches=[
            {
                "path": str(broken_py),
                "expected_sha256": sha_broken,
                "old_text": "def f(\n    x",
                "new_text": "def f(\n    x\n):",
                "check_syntax": False,
            },
            {
                "path": str(broken_py),
                "expected_sha256": sha_broken,
                "old_text": "return 0",
                "new_text": "    return x",
                "check_syntax": True,
            },
        ],
        stop_on_error=True,
    )
    assert repaired["succeeded"] == 2
    assert repaired["failed"] == 0


def test_multi_file_commit_gate_baseline_drift_ttl_and_transient_lock_retry(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    proj = cfg.inbox_dir / "lifecycle_proj"
    proj.mkdir(parents=True)

    b1 = b"A = 1\n"
    b2 = b'{\n  "k": "v1"\n}\n'
    f1 = proj / "one.py"
    f2 = proj / "two.json"
    f1.write_bytes(b1)
    f2.write_bytes(b2)

    # 1. Multi-file preview is allowed (committable=False), but Phase 3a commit rejects with zero writes
    multi_prev = patch_plan.preview_patch_plan(
        cfg,
        project_path=str(proj),
        edits=[
            {"path": "one.py", "expected_sha256": hashlib.sha256(b1).hexdigest(), "old_text": "A = 1", "new_text": "A = 2"},
            {
                "path": "two.json",
                "expected_sha256": hashlib.sha256(b2).hexdigest(),
                "old_text": '"k": "v1"',
                "new_text": '"k": "v2"',
            },
        ],
    )
    assert multi_prev["file_count"] == 2
    assert multi_prev["committable"] is False
    assert multi_prev["commit_mode"] == "multi_file_preview_only"
    with pytest.raises(ValueError, match="MULTI_FILE_COMMIT_DISABLED"):
        patch_plan.commit_patch_plan(cfg, multi_prev["preview_id"])
    assert f1.read_bytes() == b1
    assert f2.read_bytes() == b2

    # 2. TTL expiration aborts with PREVIEW_EXPIRED
    exp_prev = patch_plan.preview_patch_plan(
        cfg,
        project_path=str(proj),
        edits=[{"path": "one.py", "expected_sha256": hashlib.sha256(b1).hexdigest(), "old_text": "A = 1", "new_text": "A = 3"}],
        clock_fn=lambda: 1000.0,
    )
    with pytest.raises(ValueError, match="PREVIEW_EXPIRED"):
        patch_plan.commit_patch_plan(cfg, exp_prev["preview_id"], clock_fn=lambda: 1305.0)
    assert f1.read_bytes() == b1

    # 3. External file edit after preview aborts commit with SHA256_MISMATCH
    drift_prev = patch_plan.preview_patch_plan(
        cfg,
        project_path=str(proj),
        edits=[{"path": "one.py", "expected_sha256": hashlib.sha256(b1).hexdigest(), "old_text": "A = 1", "new_text": "A = 4"}],
    )
    f1.write_bytes(b"A = 999\n")
    with pytest.raises(ValueError, match="SHA256_MISMATCH"):
        patch_plan.commit_patch_plan(cfg, drift_prev["preview_id"])
    assert f1.read_bytes() == b"A = 999\n"

    # 4. Transient WinError 32 sharing violation retries boundedly and commits; persistent lock aborts cleanly
    f1.write_bytes(b1)
    retry_prev = patch_plan.preview_patch_plan(
        cfg,
        project_path=str(proj),
        edits=[{"path": "one.py", "expected_sha256": hashlib.sha256(b1).hexdigest(), "old_text": "A = 1", "new_text": "A = 7"}],
    )
    calls = {"n": 0}

    def _flaky_replace(src: Path | str, dst: Path | str) -> None:
        calls["n"] += 1
        if calls["n"] <= 2:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        os.replace(src, dst)

    ok_commit = patch_plan.commit_patch_plan(
        cfg, retry_prev["preview_id"], replace_fn=_flaky_replace, sleep_fn=lambda _: None
    )
    assert ok_commit["status"] == "COMMITTED"
    assert calls["n"] == 3
    assert f1.read_bytes() == b"A = 7\n"

    locked_prev = patch_plan.preview_patch_plan(
        cfg,
        project_path=str(proj),
        edits=[
            {
                "path": "one.py",
                "expected_sha256": hashlib.sha256(b"A = 7\n").hexdigest(),
                "old_text": "A = 7",
                "new_text": "A = 8",
            }
        ],
    )

    def _always_locked(src: Path | str, dst: Path | str) -> None:
        err = PermissionError("still locked")
        err.winerror = 32  # type: ignore[attr-defined]
        raise err

    with pytest.raises(PermissionError, match="TRANSIENT_LOCK_EXHAUSTED"):
        patch_plan.commit_patch_plan(
            cfg, locked_prev["preview_id"], replace_fn=_always_locked, sleep_fn=lambda _: None
        )
    assert f1.read_bytes() == b"A = 7\n"
    assert list(proj.glob(".mcp-commit-*")) == []

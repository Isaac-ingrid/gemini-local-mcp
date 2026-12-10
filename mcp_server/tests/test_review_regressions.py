"""Review regressions; isolated state only, no notifications or global config writes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_phase3_patch_plan import _make_cfg
import code_intel
import command_runner
import patch_core
import patch_plan
import server
import spec_handoff
import task_board
import workspace_fs
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError


def test_code_pack_to_patch_keeps_project_scope_and_legacy_default(tmp_path):
    cfg = _make_cfg(tmp_path)
    a, b = cfg.inbox_dir / 'a', cfg.inbox_dir / 'b'
    a.mkdir()
    b.mkdir()
    for root in (a, b):
        (root / 'main.py').write_bytes(b'value = 1\n')
    workspace_fs.set_active_directory(cfg, str(a))
    pack = code_intel.build_code_pack(cfg, project_path=str(b), rel_paths=['main.py'])
    entry = pack['files'][0]
    mcp = MCPServer(name='project-patch')
    server.register_workspace_capabilities(mcp, cfg)

    async def check():
        result = await mcp.call_tool('workspace_patch', {
            'project_path': str(b), 'path': entry['rel_path'],
            'expected_sha256': entry['sha256'], 'old_text': 'value = 1', 'new_text': 'value = 2'})
        assert not result.is_error
        assert str(tmp_path) not in result.content[0].text
    asyncio.run(check())
    assert (b / 'main.py').read_bytes() == b'value = 2\n'
    assert (a / 'main.py').read_bytes() == b'value = 1\n'
    workspace_fs.patch_text(cfg, 'main.py', entry['sha256'], 'value = 1', 'value = 3')
    assert (a / 'main.py').read_bytes() == b'value = 3\n'
    for path in ('../a/main.py', str(a / 'main.py'), 'C:main.py'):
        with pytest.raises(PermissionError):
            workspace_fs.patch_text(cfg, path, entry['sha256'], 'value = 1', 'value = 9', project_path=str(b))
    aliased = code_intel.build_code_pack(cfg, project_path='@workspace', rel_paths=['inbox/b/main.py'])
    workspace_fs.patch_text(cfg, aliased['files'][0]['rel_path'], aliased['files'][0]['sha256'],
                            'value = 2', 'value = 4', project_path='@workspace')
    assert (b / 'main.py').read_bytes() == b'value = 4\n'


def test_new_query_parameters_through_real_mcp_schema(tmp_path):
    cfg = _make_cfg(tmp_path)
    (cfg.inbox_dir / 'a.py').write_bytes(b'VALUE = 1\nvalue = 2\n')
    (cfg.inbox_dir / 'b.txt').write_bytes(b'value = 3\n')
    mcp = MCPServer(name='scoped-search')
    server.register_workspace_capabilities(mcp, cfg, remote_mode=True)
    async def check():
        result = await mcp.call_tool('workspace_code_pack', {'project_path': str(cfg.inbox_dir),
            'query': 'VALUE', 'case_sensitive': True, 'glob': '*.py'})
        assert not result.is_error
        assert [(m['rel_path'], m['line']) for m in json.loads(result.content[0].text)['matches']] == [('a.py', 1)]
    asyncio.run(check())


def test_readonly_project_patch_and_task_prompt_never_write(tmp_path):
    cfg = _make_cfg(tmp_path, exec_profile='read_only')
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in cfg.data_dir.iterdir()}
    with pytest.raises(PermissionError, match='EXEC_PROFILE_READ_ONLY'):
        workspace_fs.patch_text(cfg, 'missing.py', '0' * 64, 'old', 'new', project_path='@workspace')
    mcp = MCPServer(name='readonly-prompt')
    server.register_workspace_capabilities(mcp, cfg)
    async def check():
        prompt = await mcp.get_prompt('start_task_mode', {'goal': 'audit'})
        assert '不调用 task_create' in prompt.messages[0].content.text
        assert 'workspace_code_pack' in prompt.messages[0].content.text
    asyncio.run(check())
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in cfg.data_dir.iterdir()} == before


def test_preview_discloses_gate_and_locates_sanitized_file_errors(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    for name in ('a.py', 'b.py'):
        (cfg.inbox_dir / name).write_bytes(b'X = 1\n')
    edits = [{'path': name, 'expected_sha256': hashlib.sha256(b'X = 1\n').hexdigest(),
              'old_text': 'X = 1', 'new_text': 'X = 2'} for name in ('a.py', 'b.py')]
    pack = patch_plan.preview_patch_plan(cfg, project_path=str(cfg.inbox_dir), edits=edits)
    assert pack['committable'] is False and 'one file' in pack['next_action']
    with pytest.raises(ValueError, match='does not consume preview_id'):
        patch_plan.commit_patch_plan(cfg, pack['preview_id'])
    mcp = MCPServer(name='preview-errors')
    server.register_workspace_capabilities(mcp, cfg)
    async def check():
        edits[1]['path'] = 'missing.py'
        with pytest.raises(ToolError) as caught:
            await mcp.call_tool('workspace_patch_preview', {'project_path': str(cfg.inbox_dir), 'edits': edits})
        assert 'edits[1]' in str(caught.value) and 'missing.py' in str(caught.value)
        assert str(tmp_path) not in str(caught.value)
        edits[1]['path'] = 'b.py'
        original = patch_plan.fs_guard.read_verified_file_snapshot
        def inaccessible(cfg, path, **kwargs):
            if path.name == 'b.py':
                raise PermissionError(13, 'private OS path', str(path))
            return original(cfg, path, **kwargs)
        with monkeypatch.context() as scoped:
            scoped.setattr(patch_plan.fs_guard, 'read_verified_file_snapshot', inaccessible)
            with pytest.raises(ToolError) as denied:
                await mcp.call_tool('workspace_patch_preview', {'project_path': str(cfg.inbox_dir), 'edits': edits})
        assert 'edits[1]' in str(denied.value) and 'b.py' in str(denied.value)
        assert 'FILESYSTEM_ERROR' in str(denied.value) and str(tmp_path) not in str(denied.value)
    asyncio.run(check())


def test_recovery_reports_relative_target_and_safe_root_cause(tmp_path):
    from test_write_transactions import prepare
    cfg, target, pid = prepare(tmp_path)
    def crash(*args, **kwargs):
        raise SystemExit('crash')
    with pytest.raises(SystemExit):
        patch_plan.commit_patch_plan(cfg, pid, replace_fn=crash)
    target.write_bytes(b'A = 999\n')
    with pytest.raises(ValueError) as caught:
        patch_plan.commit_patch_plan(cfg, pid)
    message = str(caught.value)
    assert 'RECOVERY_REQUIRED' in message and target.name in message
    assert 'differs from both' in message and 'workspace_read' in message
    assert str(tmp_path) not in message


@pytest.mark.parametrize('raw,name,old,new,code', [
    (b'a=1\r\nb=2\n', 'a.txt', 'a=1\nb=2\n', 'a=3\nb=4\n', 'MIXED_NEWLINE_CONFLICT'),
    ('名称=1\n'.encode('cp936'), 'a.txt', '名称=1', '名称="😀"', 'ENCODING_CONFLICT'),
    (b'a=1\n', 'a.py', 'a=1', 'a=', 'SYNTAX_ERROR')])
def test_patch_errors_include_action_without_writing(raw, name, old, new, code):
    with pytest.raises(ValueError) as caught:
        patch_core.compute_surgical_patch(raw, hashlib.sha256(raw).hexdigest(), name,
            expected_sha256=hashlib.sha256(raw).hexdigest(), old_text=old, new_text=new)
    assert code in str(caught.value) and 'Next:' in str(caught.value)


def test_missing_db_queries_never_create_state(tmp_path):
    cfg = _make_cfg(tmp_path)
    for fp in cfg.data_dir.glob("tasks.db*"):
        fp.unlink()
    assert task_board.list_tasks(cfg) == {"count": 0, "tasks": []}
    with pytest.raises(KeyError):
        task_board.get_task(cfg, "absent")
    with pytest.raises(KeyError):
        command_runner.get_run_status(cfg, "absent")
    assert not list(cfg.data_dir.glob("tasks.db*"))


def test_spec_status_cannot_read_secret(tmp_path):
    cfg = _make_cfg(tmp_path)
    (cfg.inbox_dir / ".env").write_text("API_KEY=private", encoding="utf-8")
    (cfg.inbox_dir / "LATEST_SPEC.json").write_text(json.dumps({"spec_filename": ".env"}))
    with pytest.raises(PermissionError):
        spec_handoff.read_spec_status(cfg, include_spec_content=True)


@pytest.mark.parametrize("header", ["", "# coding: utf-8\n"])
def test_python_precheck_compiles_final_bytes(header):
    raw = (header + "name = '中文'\nvalue = 1\n").encode("cp936")
    with pytest.raises(ValueError, match="SYNTAX_ERROR"):
        patch_core.compute_surgical_patch(raw, hashlib.sha256(raw).hexdigest(), "legacy.py",
            expected_sha256=hashlib.sha256(raw).hexdigest(), old_text="value = 1", new_text="value = 2")


def test_explicit_pack_checks_deadline(tmp_path):
    cfg = _make_cfg(tmp_path)
    (cfg.inbox_dir / "a.py").write_text("x = 1\n")
    ticks = iter([0., 2.])
    pack = code_intel.build_code_pack(cfg, project_path=str(cfg.inbox_dir), rel_paths=["a.py"],
                                    clock_fn=lambda: next(ticks, 2.))
    assert pack["truncated"]
    assert pack["truncate_reason"] == "time_budget_exceeded"
    assert pack["files"] == []


def test_code_pack_actual_mcp_text_budget(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    for idx in range(8):
        (cfg.inbox_dir / f"m{idx}.py").write_text("\n".join(f"def fn_{n}(): return '中文'" for n in range(50)), encoding="utf-8")
    monkeypatch.setattr(code_intel, "REMOTE_MAX_RESPONSE_BYTES", 4000)
    mcp = MCPServer(name="budget")
    server.register_workspace_capabilities(mcp, cfg, remote_mode=True)
    async def check():
        res = await mcp.call_tool("workspace_code_pack", {"project_path": str(cfg.inbox_dir),
                             "rel_paths": [f"m{i}.py" for i in range(8)]})
        raw = res.content[0].text.encode("utf-8")
        assert len(raw) <= 4000
        assert json.loads(raw)["response_bytes"] == len(raw)
        with pytest.raises(ToolError) as exc:
            await mcp.call_tool("workspace_read", {"path": str(tmp_path / "not_allowed")})
        assert str(tmp_path) not in str(exc.value)
        with pytest.raises(ToolError) as exc:
            await mcp.call_tool("workspace_read", {"path": str(cfg.inbox_dir / "absent.txt")})
        assert str(tmp_path) not in str(exc.value)
    asyncio.run(check())


def test_existing_db_read_tools_leave_files_and_status_unchanged(tmp_path):
    cfg = _make_cfg(tmp_path)
    with task_board.connect_db(cfg.db_path) as conn:
        conn.execute("INSERT INTO runs (id,command,shell,cwd,pid,status,log_path,started_at) "
                     "VALUES ('dead','noop','python','.',-1,'running','inbox/absent.log','now')")
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in cfg.data_dir.iterdir()}
    assert task_board.list_tasks(cfg)["count"] == 0
    assert command_runner.get_run_status(cfg, "dead")["status"] == "failed"
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in cfg.data_dir.iterdir()} == before
    with task_board.connect_db_readonly(cfg.db_path) as conn:
        assert conn.execute("SELECT status FROM runs WHERE id='dead'").fetchone()[0] == "running"
        with pytest.raises(Exception, match="readonly"):
            conn.execute("DELETE FROM runs")


def test_active_wal_snapshot_returns_latest_committed_rows_without_disk_writes(tmp_path):
    cfg = _make_cfg(tmp_path)
    with task_board.connect_db(cfg.db_path) as writer:
        writer.execute("INSERT INTO tasks VALUES ('latest','title','goal','pending','normal','.', '', 'now','now')")
        writer.commit()
        before = {p.name: p.read_bytes() for p in cfg.data_dir.iterdir()}
        assert task_board.get_task(cfg, "latest")["title"] == "title"
        assert {p.name: p.read_bytes() for p in cfg.data_dir.iterdir()} == before


@pytest.mark.parametrize("name", [".env", "private.key", "clean.txt"])
def test_hardlink_aliases_cannot_expose_credentials_or_data(tmp_path, name):
    import os
    cfg = _make_cfg(tmp_path)
    original = (cfg.data_dir / name) if name == "clean.txt" else (cfg.inbox_dir / name)
    original.write_text("PRIVATE=secret", encoding="utf-8")
    alias = cfg.inbox_dir / "ordinary.txt"
    os.link(original, alias)
    try:
        with pytest.raises(PermissionError, match="PROTECTED_HARDLINK_ALIAS"):
            workspace_fs.read_text(cfg, "inbox/ordinary.txt")
        with pytest.raises(PermissionError, match="PROTECTED_HARDLINK_ALIAS"):
            code_intel.build_code_pack(cfg, project_path=str(cfg.inbox_dir), rel_paths=["ordinary.txt"])
    finally:
        alias.unlink()


def test_slice_end_line_tracks_byte_trimming(tmp_path):
    cfg = _make_cfg(tmp_path)
    (cfg.inbox_dir / "lines.txt").write_text("\n".join("line " + str(i) + " x" * 100 for i in range(100)))
    pack = code_intel.build_code_pack(cfg, project_path=str(cfg.inbox_dir), rel_paths=["lines.txt"],
                                    start_line=1, line_count=100, include_outline=False, max_response_bytes=1600)
    sl = pack["files"][0]["slice"]
    assert sl["truncated"]
    assert sl["end_line"] == len(sl["content"].splitlines())


def test_read_tools_do_not_refresh_git_index(tmp_path):
    import os
    import git_tools
    from test_server import _init_git_repo
    cfg = _make_cfg(tmp_path)
    repo = cfg.inbox_dir / "git-repo"
    _init_git_repo(repo)
    workspace_fs.set_active_directory(cfg, str(repo))
    readme = repo / "README.md"
    stat = readme.stat()
    os.utime(readme, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    index = repo / ".git" / "index"
    before = index.read_bytes(), index.stat().st_mtime_ns
    workspace_fs.list_allowed_roots_info(cfg)
    assert git_tools.git_read(cfg, "status", repo_path=str(repo))["ok"]
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before

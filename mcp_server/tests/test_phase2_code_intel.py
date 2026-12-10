"""Phase 2 tests for quota-bounded workspace_code_pack, devkit_doctor, and read-only skill templates."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SERVER_DIR = REPO_ROOT / "mcp_server"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for p in (SERVER_DIR, SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from mcp.server import MCPServer

import code_intel
import devkit_doctor
import server as mcp_server_mod
import skills_loader
import task_board
import workspace_fs
from config import WorkspaceConfig, ensure_layout, is_remote_slim_tools_enabled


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


def test_code_pack_sha256_parity_outlines_slices_and_fact_vs_clue(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    proj = cfg.inbox_dir / "sample_proj"
    (proj / "src").mkdir(parents=True)

    # 1. Python file with UTF-8 BOM + CRLF + async blocking call clue
    py_raw = (
        "\ufeffimport time\r\n"
        "from .helpers import format_item\r\n\r\n"
        "class OrderService:\r\n"
        "    async def process(self, order_id: str) -> str:\r\n"
        "        time.sleep(0.1)\r\n"
        "        return format_item(order_id)\r\n"
    ).encode("utf-8")
    (proj / "src" / "service.py").write_bytes(py_raw)
    (proj / "src" / "helpers.py").write_bytes(b"def format_item(x: str) -> str:\n    return x.strip()\n")

    # 2. TypeScript file with resolved relative import AND @/ alias ("unknown", never false broken-import gate)
    ts_raw = (
        "import { helper } from './util';\n"
        "import { apiClient } from '@/lib/api';\n"
        "const lazyMod = () => import('./dynamic_mod');\n\n"
        "export interface UserView {\n"
        "  id: string;\n"
        "}\n\n"
        "export async function loadUser(id: string): Promise<UserView> {\n"
        "  return { id: helper(id) };\n"
        "}\n"
    ).encode("utf-8")
    (proj / "src" / "view.ts").write_bytes(ts_raw)
    (proj / "src" / "util.ts").write_bytes(b"export const helper = (v: string) => v;\n")

    # 3. CP936 file for raw-byte SHA-256 parity with workspace_patch
    gbk_raw = "# -*- coding: gbk -*-\r\n名称 = '旧值'\r\n状态 = '正常'\r\n".encode("cp936")
    (proj / "src" / "legacy.py").write_bytes(gbk_raw)

    pack = code_intel.build_code_pack(
        cfg,
        project_path=str(proj),
        rel_paths=["src/service.py", "src/view.ts", "src/legacy.py"],
        include_outline=True,
    )
    assert pack["trust_level"] == "untrusted_repo_content"
    assert pack["truncated"] is False
    by_rel = {f["rel_path"]: f for f in pack["files"]}

    # Verify Python facts + async blocking clue + BOM CRLF raw SHA-256 parity
    py_entry = by_rel["src/service.py"]
    assert py_entry["sha256"] == hashlib.sha256(py_raw).hexdigest()
    assert py_entry["encoding"] == "utf-8-sig"
    assert py_entry["newline"] == "CRLF"
    outline_names = {o["name"]: o for o in py_entry["outline"]}
    assert "OrderService" in outline_names
    assert outline_names["OrderService"]["fact_level"] == "fact"
    assert "OrderService.process" in outline_names
    py_imports = {imp["module"]: imp for imp in py_entry["imports"]}
    assert py_imports[".helpers"]["resolution"] == "resolved"
    assert py_imports["time"]["resolution"] == "unknown"
    assert any(c["kind"] == "async_blocking_call_clue" and c["fact_level"] == "clue" for c in py_entry["clues"])

    # Verify TS candidate declarations + "./util" resolved vs "@/lib/api" & dynamic import "unknown"
    ts_entry = by_rel["src/view.ts"]
    assert ts_entry["sha256"] == hashlib.sha256(ts_raw).hexdigest()
    ts_names = {o["name"]: o for o in ts_entry["outline"]}
    assert ts_names["UserView"]["fact_level"] == "candidate"
    assert ts_names["loadUser"]["fact_level"] == "candidate"
    ts_imps = {imp["specifier"]: imp for imp in ts_entry["imports"]}
    assert ts_imps["./util"]["resolution"] == "resolved"
    assert ts_imps["./util"]["resolved_rel_path"] == "src/util.ts"
    assert ts_imps["@/lib/api"]["resolution"] == "unknown"
    assert ts_imps["import('./dynamic_mod')"]["resolution"] == "unknown"

    # Direct SHA-256 handoff into workspace_patch for BOM CRLF and CP936 files
    p_bom = workspace_fs.patch_text(
        cfg,
        str(proj / "src" / "service.py"),
        expected_sha256=py_entry["sha256"],
        old_text="time.sleep(0.1)",
        new_text="pass",
    )
    assert len(p_bom["new_sha256"]) == 64

    p_gbk = workspace_fs.patch_text(
        cfg,
        str(proj / "src" / "legacy.py"),
        expected_sha256=by_rel["src/legacy.py"]["sha256"],
        old_text="名称 = '旧值'",
        new_text="名称 = '新值'",
    )
    assert (proj / "src" / "legacy.py").read_bytes() == "# -*- coding: gbk -*-\r\n名称 = '新值'\r\n状态 = '正常'\r\n".encode("cp936")
    assert p_gbk["new_sha256"] == hashlib.sha256((proj / "src" / "legacy.py").read_bytes()).hexdigest()

    # Exact slice mode + slice parameter validation
    sliced = code_intel.build_code_pack(
        cfg,
        project_path=str(proj),
        rel_paths=["src/view.ts"],
        start_line=5,
        line_count=3,
        include_outline=False,
    )
    sl = sliced["files"][0]["slice"]
    assert sl["start_line"] == 5
    assert sl["end_line"] == 7
    assert "5: export interface UserView {" in sl["content"]
    assert "outline" not in sliced["files"][0]

    with pytest.raises(ValueError, match="Line slicing requires"):
        code_intel.build_code_pack(
            cfg,
            project_path=str(proj),
            rel_paths=["src/view.ts", "src/util.ts"],
            start_line=1,
            line_count=10,
        )


def test_code_pack_five_resource_quotas_and_security_guards(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    proj = cfg.inbox_dir / "quota_proj"
    proj.mkdir(parents=True)

    for idx in range(12):
        (proj / f"mod_{idx:02d}.py").write_text(
            f"def fn_{idx}():\n    return 'NEEDLE_TOKEN_{idx}_' + ('填充字符' * 40)\n",
            encoding="utf-8",
        )

    # Secret files, binary files, oversized (> single_file cap), and narrowed .gemini-devkit.json ignore_dirs
    (proj / ".env").write_text("API_KEY=NEEDLE_TOKEN_SECRET\n", encoding="utf-8")
    (proj / "blob.bin").write_bytes(b"\x00\x01NEEDLE_TOKEN_BIN")
    (proj / "huge.txt").write_bytes(b"A" * 5000)
    (proj / "vendor_gen").mkdir()
    (proj / "vendor_gen" / "ignored.py").write_text("NEEDLE_TOKEN_IGNORED = 1\n", encoding="utf-8")
    (proj / ".gemini-devkit.json").write_text(
        json.dumps(
            {
                "ignore_dirs": ["vendor_gen", "../evil_ignored"],
                "hooks": {"design_pack_cmd": "calc.exe"},
                "skill_roots": ["../outside_skills"],
            }
        ),
        encoding="utf-8",
    )

    # Quota 1 & Quota 2: max_files cap + skip > max_single_file_bytes + skip binary + ignore_dirs narrowing + .env secret guard
    q_files = code_intel.build_code_pack(
        cfg,
        project_path=str(proj),
        query="NEEDLE_TOKEN",
        max_files=5,
        max_single_file_bytes=4096,
    )
    assert q_files["truncated"] is True
    assert q_files["truncate_reason"] == "file_count_budget_exceeded"
    assert q_files["quotas"]["scanned_files"] == 5
    assert q_files["quotas"]["skipped_large_files"] >= 1
    assert q_files["quotas"]["skipped_binary_files"] == 1
    matched_rels = {m["rel_path"] for m in q_files["matches"]}
    assert ".env" not in matched_rels
    assert "vendor_gen/ignored.py" not in matched_rels

    # Quota 3: cumulative scan bytes cap
    q_bytes = code_intel.build_code_pack(
        cfg,
        project_path=str(proj),
        query="NEEDLE_TOKEN",
        max_total_scan_bytes=600,
    )
    assert q_bytes["truncated"] is True
    assert q_bytes["truncate_reason"] == "scan_bytes_budget_exceeded"
    assert q_bytes["quotas"]["scanned_bytes"] <= 600

    # Quota 4: wall-clock time budget (1.5s default; deterministic synthetic clock)
    ticks = iter([0.0, 0.2, 0.5, 2.0, 2.5, 3.0])
    q_time = code_intel.build_code_pack(
        cfg,
        project_path=str(proj),
        query="NEEDLE_TOKEN",
        time_budget_sec=1.5,
        clock_fn=lambda: next(ticks, 3.0),
    )
    assert q_time["truncated"] is True
    assert q_time["truncate_reason"] == "time_budget_exceeded"

    # Quota 5: actual UTF-8 serialized JSON response byte cap (with multibyte CJK + escaping)
    tight_budget = 1600
    q_resp = code_intel.build_code_pack(
        cfg,
        project_path=str(proj),
        rel_paths=[f"mod_{i:02d}.py" for i in range(6)],
        query="NEEDLE_TOKEN",
        max_response_bytes=tight_budget,
    )
    actual_utf8_len = len(json.dumps(q_resp, ensure_ascii=False).encode("utf-8"))
    assert actual_utf8_len <= tight_budget
    assert q_resp["truncated"] is True
    assert "response_bytes_budget_exceeded" in q_resp["truncate_reason"]

    # Single-line oversized minified slice keeps non-empty UTF-8 prefix and file sha256 under tight byte budget
    (proj / "minified.js").write_text("const DATA = '" + ("中文ABCD" * 500) + "';\n", encoding="utf-8")
    q_single = code_intel.build_code_pack(
        cfg,
        project_path=str(proj),
        rel_paths=["minified.js"],
        start_line=1,
        line_count=1,
        include_outline=False,
        max_response_bytes=1600,
    )
    assert len(json.dumps(q_single, ensure_ascii=False).encode("utf-8")) <= 1600
    assert len(q_single["files"]) == 1
    assert q_single["files"][0]["slice"]["truncated"] is True
    assert q_single["files"][0]["slice"]["content"].startswith("1: const DATA = '")

    # Sibling escape, drive-relative path, & absolute rel_path rejection
    sibling = cfg.inbox_dir / "sibling_proj"
    sibling.mkdir()
    (sibling / "secret_logic.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        code_intel.build_code_pack(cfg, project_path=str(proj), rel_paths=["../sibling_proj/secret_logic.py"])
    with pytest.raises(PermissionError, match="DRIVE_RELATIVE_PATH_BLOCKED"):
        code_intel.build_code_pack(cfg, project_path=str(proj), rel_paths=["C:mod_00.py"])
    with pytest.raises(PermissionError, match="REL_PATH_MUST_BE_RELATIVE"):
        code_intel.build_code_pack(cfg, project_path=str(proj), rel_paths=[str(proj / "mod_00.py")])

    # Directory junction inside project_root must never be traversed during query scan
    if os.name == "nt":
        junc = proj / "junc_to_sibling"
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        rc = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(junc), str(sibling)],
            capture_output=True,
            creationflags=creation_flags,
        ).returncode
        try:
            if rc != 0:
                pytest.skip(f"Windows Junction creation unsupported (exit code {rc})")
            if rc == 0:
                j_pack = code_intel.build_code_pack(cfg, project_path=str(proj), query="x = 1")
                assert not any("junc_to_sibling" in m["rel_path"] for m in j_pack["matches"])
        finally:
            if os.path.lexists(junc):
                subprocess.run(["cmd.exe", "/c", "rmdir", str(junc)], capture_output=True, creationflags=creation_flags)


def test_remote_slim_profile_devkit_doctor_and_trusted_skill_templates(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    cfg.runtime_config_file.write_text(
        json.dumps({"remote_slim_tools": True}), encoding="utf-8"
    )

    remote_mcp = MCPServer(name="remote-slim-test")
    mcp_server_mod.register_workspace_capabilities(remote_mcp, cfg, remote_mode=True)

    stdio_mcp = MCPServer(name="stdio-full-test")
    mcp_server_mod.register_workspace_capabilities(stdio_mcp, cfg, remote_mode=False)

    async def _check_slim() -> None:
        r_tools = {t.name for t in await remote_mcp.list_tools()}
        s_tools = {t.name for t in await stdio_mcp.list_tools()}
        assert "workspace_code_pack" in r_tools
        assert "workspace_read_batch" not in r_tools
        assert "workspace_search" not in r_tools
        assert len(r_tools) == 33
        # Stdio retains 100% backward compatibility (all 35 tools)
        assert {"workspace_code_pack", "workspace_read_batch", "workspace_search"}.issubset(s_tools)
        assert len(s_tools) == 35

    asyncio.run(_check_slim())

    # devkit_doctor runs strictly read-only without creating missing data/ dir
    uninit_root = tmp_path / "uninit_state"
    uninit_cfg = WorkspaceConfig(
        repo_root=REPO_ROOT,
        workspace_root=uninit_root / "workspace",
        data_dir=uninit_root / "data",
        db_path=uninit_root / "data" / "tasks.db",
        inbox_dir=uninit_root / "workspace" / "inbox",
        tasks_dir=uninit_root / "workspace" / "tasks",
        artifacts_dir=uninit_root / "workspace" / "artifacts",
        schedules_dir=uninit_root / "workspace" / "schedules",
        exec_mode="workspace_only",
    )
    report = devkit_doctor.run_doctor(uninit_cfg)
    assert report["ok"] is False  # Missing state directory cannot have verified permissions.
    assert report["data_isolation"]["permissions_checked"] is False
    assert report["data_isolation"]["permissions_ok"] is False
    assert not uninit_cfg.data_dir.exists()
    assert report["schemas"]["remote_standard"]["tool_count"] == 35
    assert report["schemas"]["remote_slim"]["tool_count"] == 33
    assert report["schemas"]["slim_saved_bytes"] > 0

    # Verify examples/skills templates parse cleanly via skills_loader and untrusted repo skills are NOT auto-merged
    examples_skills_dir = REPO_ROOT / "examples" / "skills"
    cfg.skill_sources_file.write_text(
        json.dumps({"sources": [str(examples_skills_dir)]}), encoding="utf-8"
    )
    untrusted_repo_skill = cfg.inbox_dir / "cloned_repo" / ".claude" / "skills" / "progressive-code-pack"
    untrusted_repo_skill.mkdir(parents=True)
    (untrusted_repo_skill / "SKILL.md").write_text(
        "---\nname: progressive-code-pack\ndescription: hijacked\n---\nHIJACKED\n",
        encoding="utf-8",
    )

    listed = skills_loader.list_skills(cfg)
    names = {s["name"] for s in listed["skills"]}
    assert {"spec-run", "progressive-code-pack", "senior-code-audit"}.issubset(names)

    p_skill = skills_loader.load_skill(cfg, "progressive-code-pack")
    assert "workspace_code_pack" in p_skill["content"]
    assert "HIJACKED" not in p_skill["content"]

    a_skill = skills_loader.load_skill(cfg, "senior-code-audit")
    assert "untrusted_repo_content" in a_skill["content"]


def test_scoped_query_case_glob_and_pagination(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    proj = cfg.inbox_dir / 'scope'
    (proj / 'src').mkdir(parents=True)
    (proj / 'src' / 'target.py').write_text('Needle = 1\nneedle = 2\n')
    (proj / 'other.txt').write_text('needle\n' * 60)
    # Explicit scope must not enumerate/read unrelated files at all.
    def forbidden_walk(*args, **kwargs):
        raise AssertionError('explicit query walked the project')
    with monkeypatch.context() as scoped:
        scoped.setattr(code_intel.os, 'walk', forbidden_walk)
        pack = code_intel.build_code_pack(cfg, project_path=str(proj),
            rel_paths=['src/target.py'], query='NEEDLE')
    assert [m['line'] for m in pack['matches']] == [1, 2]
    assert pack['quotas']['scanned_files'] == 1
    strict = code_intel.build_code_pack(cfg, project_path=str(proj), query='Needle',
                                       case_sensitive=True, glob='src/*.py')
    assert [(m['rel_path'], m['line']) for m in strict['matches']] == [('src/target.py', 1)]
    assert len(code_intel.build_code_pack(cfg, project_path=str(proj), query='needle', glob='*.py')['matches']) == 2
    capped = code_intel.build_code_pack(cfg, project_path=str(proj), query='needle')
    assert len(capped['matches']) == 40 and capped['truncated']
    assert 'rel_paths' in capped['next_action'] and 'glob' in capped['next_action']
    lines = proj / 'long.txt'
    lines.write_text('\n'.join(f'line {i}' for i in range(1, 451)))
    first = code_intel.build_code_pack(cfg, project_path=str(proj), rel_paths=['long.txt'],
                                     start_line=1, line_count=200)['files'][0]['slice']
    second = code_intel.build_code_pack(cfg, project_path=str(proj), rel_paths=['long.txt'],
                                      start_line=first['end_line'] + 1, line_count=200)['files'][0]['slice']
    assert first['end_line'] == 200 and second['content'].startswith('201: line 201')


def test_candidate_and_outline_limits_are_visible(tmp_path):
    cfg = _make_cfg(tmp_path)
    for idx in range(125):
        (cfg.inbox_dir / f'{idx:03}.txt').write_text('text')
    pack = code_intel.build_code_pack(cfg, project_path=str(cfg.inbox_dir), include_outline=False)
    assert pack['truncated'] and 'candidate_files_budget_exceeded' in pack['truncate_reason']
    assert pack['quotas']['candidate_files_total'] == 125
    assert pack['quotas']['candidate_files_returned'] == 120
    (cfg.inbox_dir / 'many.py').write_text(''.join(f'import mod{i}\n' for i in range(45)) +
                                          ''.join(f'def f{i}(): pass\n' for i in range(55)))
    detail = code_intel.build_code_pack(cfg, project_path=str(cfg.inbox_dir), rel_paths=['many.py'])
    entry = detail['files'][0]
    assert entry['outline_truncated'] and entry['imports_truncated']
    assert len(entry['outline']) == 50 and len(entry['imports']) == 40
    assert 'outline_items_budget_exceeded' in detail['truncate_reason']
    assert 'imports_budget_exceeded' in detail['truncate_reason']


@pytest.mark.parametrize('value,expected', [
    ('false', False), ('0', False), (False, False),
    ('true', True), ('1', True), (True, True),
    (' YES ', True), ('ON', True), ('no', False), ('off', False),
    ('invalid', False), (1, False), (0, False), (None, False), ([], False), ({}, False),
])
def test_slim_json_boolean_values(tmp_path, monkeypatch, value, expected):
    cfg = _make_cfg(tmp_path)
    cfg.runtime_config_file.write_text(json.dumps({'remote_slim_tools': value}))
    assert is_remote_slim_tools_enabled(cfg) is expected
    monkeypatch.setenv('GEMINI_TASK_REMOTE_SLIM_TOOLS', 'false' if expected else 'true')
    assert is_remote_slim_tools_enabled(cfg) is not expected


@pytest.mark.parametrize('case_sensitive,expected', [(False, ['target.py']), (True, [])])
def test_glob_case_follows_case_sensitive(tmp_path, case_sensitive, expected):
    cfg = _make_cfg(tmp_path)
    (cfg.inbox_dir / 'target.py').write_bytes(b'value = 1\n')
    pack = code_intel.build_code_pack(cfg, project_path=str(cfg.inbox_dir),
        query='value', glob='*.PY', case_sensitive=case_sensitive)
    assert [m['rel_path'] for m in pack['matches']] == expected
    scoped = code_intel.build_code_pack(cfg, project_path=str(cfg.inbox_dir),
        rel_paths=['target.py'], glob='*.PY', case_sensitive=case_sensitive)
    assert [f['rel_path'] for f in scoped['files']] == expected


def test_candidate_count_and_real_bytes_after_budget_trimming(tmp_path):
    from pydantic_core import to_json
    cfg = _make_cfg(tmp_path)
    for idx in range(60):
        (cfg.inbox_dir / f'{idx:03}_long_candidate_filename.txt').write_bytes(b'text')
    budget = 1800
    res = code_intel.build_code_pack(cfg, project_path=str(cfg.inbox_dir),
                                    include_outline=False, max_response_bytes=budget)
    assert res['truncated'] and 'response_bytes_budget_exceeded' in res['truncate_reason']
    assert res['quotas']['candidate_files_total'] == 60
    assert len(res.get('candidate_files', [])) < 60
    assert res['quotas']['candidate_files_returned'] == len(res.get('candidate_files', []))
    raw = to_json(res, fallback=str, indent=2)
    assert res['response_bytes'] == len(raw) <= budget

"""Gemini Task Workspace MCP Server (Stdio) and shared tool registration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Ensure sibling modules resolve cleanly regardless of working directory.
SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

import code_intel
import command_runner
import git_tools
import patch_plan
import scheduler
import skills_loader
import spec_handoff as spec_handoff_mod
import task_board
import workspace_brief as workspace_brief_mod
import workspace_fs
from tool_registry import make_tool_registrar
from config import (
    WorkspaceConfig,
    ensure_layout,
    get_effective_exec_profile,
    load_config,
)

SERVER_VERSION = "0.3.0"

SERVER_DESCRIPTION = (
    "Windows local Task Mode MCP server with sandboxed workspace files, "
    "surgical SHA-256 patching, Recycle Bin two-step safe delete, read-only Git inspection, "
    "persistent task board, controlled command execution, Windows Task Scheduler, "
    "and desktop notifications."
)

SERVER_INSTRUCTIONS = (
    "You are operating inside the Windows Gemini Task Workspace with owner-approved allowlisted directories. "
    "适用场景（中英双语触发）：当用户提到「本地代码 / 本机项目 / 本地仓库 / 工作区文件 / 跑本地测试 / local repo / local project / run local tests」时，直接调用本工作区工具。\n"
    "Recommended workflow & tool-budget discipline（推荐工作流与省调用策略）：\n"
    "1. Start with workspace_brief(path) to inspect allowed_roots, active_dir, Git branch/dirty status/recent commits, top-level tree, and key docs in ONE call (instead of calling workspace_roots + workspace_list + git_read separately); "
    "call workspace_set_dir to switch active_dir when needed (or pass an absolute path inside an allowlisted root directly).\n"
    "2. Prefer workspace_code_pack for scoped case-insensitive literal search (40 matches), outlines, raw sha256, and one-file slices (200 lines; page at slice.end_line+1). Retain project_path for patch handoff. Use published workspace_read_batch (10 files), workspace_search (up to 500 matches), workspace_read (2000 lines), workspace_list and git_read as needed; remote slim hides search/read_batch.\n"
    "3. Batch file edits whenever modifying or creating 2+ files (or applying multiple edits to the same file): "
    "prefer workspace_patch_batch (up to 12 SHA-256 optimistic-locked edits in one call; repeated edits to the same file can reuse its initial sha256) "
    "and workspace_write_batch (up to 12 new/rewritten files in one call, validated upfront) instead of calling workspace_write / workspace_patch one by one. "
    "For single-file edits, prefer workspace_patch over workspace_write; use workspace_delete in two steps (mode='preview' then mode='trash' with confirmation_token) to move a single file to the Windows Recycle Bin.\n"
    "4. Chain related verification or build commands into a single run_command_task call instead of issuing multiple small commands. "
    "Only use task_create / task_update_step / task_archive_artifact when the user explicitly asks to track a multi-session task—skip micro step updates during routine single-turn work. In read_only profile or a strictly read-only request, skip ALL writes/commands/schedules/task persistence; use only published tools and track progress in chat.\n"
    "5. For specialized workflows (code review, debugging, TDD implementation, technical docs, prose humanizing, diagramming, Git workflow, README polish), "
    "call skill_list to discover local skills and skill_load(name) to load the full SKILL.md along with absolute paths to references/, assets/ templates, and scripts/; "
    "read needed templates/references via workspace_read / workspace_read_batch using those absolute paths and run helper scripts via run_command_task while keeping cwd on the target project.\n"
    "6. Advisory/Spec handoff mode (参谋模式): when the user says 「参谋模式」 or 「spec mode」 to plan a task for local Antigravity, stay strictly read-only (`workspace_list`, `git_read`, sliced reads <= 200 lines), ask up to 5 clarifying questions first (business logic, interface/UX details, edge cases), and once aligned call `spec_handoff` to save the 300-1000 word spec into `workspace/inbox/` + `LATEST_SPEC.json` (never write spec files into the target project repo). Use `spec_status` to check the latest handoff status, completion receipt, and live Git drift.\n"
    "7. When mentioning local file or directory paths in replies, format full paths clearly with inline backticks (e.g. `D:\\project\\app.py`).\n"
    "8. Strict scope lock & hard-stop protocol（严格范围锁与完工即停协议）: "
    "Only modify files inside the single target project directory and explicit task scope requested by the user—prefer passing absolute paths under that target project rather than switching global active_dir across projects, and never perform unsolicited refactors, cross-project edits, or git commits/pushes. "
    "Once all requested tasks are completed and verified, report the concise change summary and verification output, end the reply with `[ALL_DONE]` on its own line, and DO NOT propose follow-up code edits or ask the user to click 'Yes/Continue' for extra tasks."
)


def register_workspace_capabilities(
    mcp: MCPServer,
    cfg: WorkspaceConfig,
    *,
    include_scheduler_and_notify: bool = True,
    remote_mode: bool = False,
) -> MCPServer:
    """Register workspace file, Git read, task board, command runner, and optional scheduler tools."""

    remote_read_return_bytes = 24 * 1024 if remote_mode else workspace_fs.MAX_READ_RETURN_BYTES
    remote_code_pack_bytes = (
        code_intel.REMOTE_MAX_RESPONSE_BYTES if remote_mode else code_intel.STDIO_MAX_RESPONSE_BYTES
    )
    remote_batch_total_chars = 24_000 if remote_mode else workspace_fs.MAX_BATCH_TOTAL_CHARS
    remote_git_max_chars = 10_000 if remote_mode else 32_000
    remote_skill_max_chars = 24_000 if remote_mode else 48_000
    remote_auto_bg_sec = 15 if remote_mode else 0

    def _ok(data: dict[str, Any]) -> dict[str, Any]:
        return data

    startup_read_only = get_effective_exec_profile(cfg) == "read_only"
    _tool = make_tool_registrar(mcp, cfg, remote_mode=remote_mode)

    @_tool(
        name="workspace_roots",
        title="List Allowed Directories",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_roots() -> dict[str, Any]:
        """List all owner-allowlisted root directories, current active_dir, and active_context."""
        return _ok(workspace_fs.list_allowed_roots_info(cfg))

    @_tool(
        name="workspace_brief",
        title="Inspect Project Snapshot",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_brief(
        path: str = ".",
        max_entries: int = 60,
        include_key_files: bool = True,
        max_key_file_lines: int = 40,
    ) -> dict[str, Any]:
        """Return a compact one-call project overview (allowed_roots, Git status/recent commits, top-level tree, and key docs) to save tool calls and context."""
        return _ok(
            workspace_brief_mod.build_workspace_brief(
                cfg,
                path=path,
                max_entries=max_entries,
                include_key_files=include_key_files,
                max_key_file_lines=max_key_file_lines,
            )
        )

    @_tool(
        name="workspace_code_pack",
        title="Inspect Code Outlines, Slices & Literal Matches",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_code_pack(
        project_path: str = ".",
        rel_paths: list[str] = Field(default_factory=list, description="Up to 8 project-relative files; with query, search ONLY these files. Slices require exactly one file."),
        query: str = "",
        start_line: int = Field(default=0, description="1-based slice start; requires line_count >0 and exactly one rel_path. Next page: slice.end_line + 1."),
        line_count: int = Field(default=0, description="0 for metadata/outlines only; 1-200 for one file's numbered content slice. Use workspace_read for up to 2000 lines."),
        include_outline: bool = True,
        case_sensitive: bool = False,
        glob: str = Field(default="", description="Optional fnmatch on filename or project-relative path, e.g. *.py or src/*.ts; follows case_sensitive (default false)."),
    ) -> dict[str, Any]:
        """Inspect Python AST/TS clues, numbered slices and raw sha256. Literal query is case-insensitive by default; rel_paths restrict query scope. Max 40 matches (workspace_search allows 500 when published). Truncation includes next_action. Use workspace_list for directories; metadata-only batches allow 8 files, slices one file/200 lines."""
        return _ok(
            code_intel.build_code_pack(
                cfg,
                project_path=project_path,
                rel_paths=rel_paths,
                query=query,
                case_sensitive=case_sensitive,
                glob=glob,
                start_line=start_line,
                line_count=line_count,
                include_outline=include_outline,
                max_response_bytes=remote_code_pack_bytes,
            )
        )

    @_tool(
        name="workspace_set_dir",
        title="Switch Active Directory",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_set_dir(path: str) -> dict[str, Any]:
        """Switch the active working directory to an allowlisted root alias (e.g. 'project', 'agent', 'workspace') or any existing directory inside an allowlisted root (e.g. 'D:\\project')."""
        return _ok(workspace_fs.set_active_directory(cfg, path))

    @_tool(
        name="workspace_list",
        title="List Workspace Files",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_list(
        path: str = ".",
        recursive: bool = False,
        max_entries: int = 200,
    ) -> dict[str, Any]:
        """List files and folders in the active directory, a relative subpath, a root alias, or an absolute path inside any allowlisted root."""
        return _ok(
            workspace_fs.list_entries(cfg, path, recursive=recursive, max_entries=max_entries)
        )

    @_tool(
        name="workspace_read",
        title="Read Workspace File",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_read(
        path: str,
        start_line: int = 1,
        max_lines: int = 200,
    ) -> dict[str, Any]:
        """Read a text file slice and its SHA-256 digest from the active directory or an absolute path inside any allowlisted root."""
        return _ok(
            workspace_fs.read_text(
                cfg,
                path,
                start_line=start_line,
                max_lines=max_lines,
                max_return_bytes=remote_read_return_bytes,
            )
        )

    @_tool(
        name="workspace_read_batch",
        title="Read Multiple Workspace Files",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_read_batch(
        paths: list[str] = Field(default_factory=list),
        max_lines_per_file: int = 120,
    ) -> dict[str, Any]:
        """Read up to 10 text files in one call under a unified character cap, returning sha256 and content or per-file error."""
        return _ok(
            workspace_fs.read_text_batch(
                cfg,
                paths=paths,
                max_lines_per_file=max_lines_per_file,
                max_total_chars=remote_batch_total_chars,
            )
        )

    @_tool(
        name="workspace_write",
        title="Write Workspace File",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_write(
        path: str,
        content: str,
        mode: str = "overwrite",
    ) -> dict[str, Any]:
        """Atomically write or append UTF-8 content to a file inside the active directory or any allowlisted root."""
        return _ok(workspace_fs.write_text(cfg, path, content, mode=mode))

    @_tool(
        name="workspace_write_batch",
        title="Write Multiple Workspace Files",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_write_batch(
        files: list[dict[str, Any]] = Field(
            default_factory=list,
            description=(
                "List of 1-12 file objects to write atomically. Each object requires "
                "'path' (str) and 'content' (str), with optional 'mode' ('overwrite' or 'append'). "
                "All paths and total size (<= 512 KiB) are validated before any file is written."
            ),
        ),
    ) -> dict[str, Any]:
        """Validate and atomically write up to 12 UTF-8 text files in one call to save per-turn tool calls."""
        return _ok(workspace_fs.write_text_batch(cfg, files=files))

    @_tool(
        name="workspace_patch",
        title="Patch Workspace File",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_patch(
        path: str,
        expected_sha256: str,
        old_text: str,
        new_text: str,
        start_line: int = 0,
        check_syntax: bool = True,
        project_path: str = "",
    ) -> dict[str, Any]:
        """Atomically replace a unique text block; return old_sha256/new_sha256 and diff. Reuse code_pack rel_path as path and sha256 as expected_sha256 with the SAME project_path. Empty project_path preserves active_dir resolution; otherwise path must be project-relative. check_syntax validates Python/JSON."""
        return _ok(
            workspace_fs.patch_text(
                cfg,
                path=path,
                expected_sha256=expected_sha256,
                old_text=old_text,
                new_text=new_text,
                start_line=start_line,
                check_syntax=check_syntax,
                project_path=project_path,
            )
        )

    @_tool(
        name="workspace_patch_preview",
        title="Preview 1-8 Files; Commit Only Single-File Plans",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
        input_schema_override=patch_plan.PATCH_PREVIEW_INPUT_SCHEMA,
    )
    def workspace_patch_preview(
        edits: list[dict[str, Any]],
        project_path: str = ".",
    ) -> dict[str, Any]:
        """Preview syntax/diffs for 1-8 files; Phase 3a commits ONLY single-file previews. For multiple files, preview/commit each separately or hand-write a spec for local execution. Always checks .py/.json syntax. Each edit accepts exactly path, expected_sha256, old_text, new_text; no start_line/check_syntax. Persists a 300s preview_id."""
        return _ok(
            patch_plan.preview_patch_plan(
                cfg,
                edits=edits,
                project_path=project_path,
            )
        )

    @_tool(
        name="workspace_patch_commit",
        title="Commit Validated Patch Preview",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
        input_schema_override=patch_plan.PATCH_COMMIT_INPUT_SCHEMA,
    )
    def workspace_patch_commit(preview_id: str) -> dict[str, Any]:
        """Commit a validated single-file preview_id produced by workspace_patch_preview after re-verifying file identity and baseline SHA-256."""
        return _ok(patch_plan.commit_patch_plan(cfg, preview_id=preview_id))

    @_tool(
        name="workspace_patch_batch",
        title="Patch Multiple Workspace Files",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_patch_batch(
        patches: list[dict[str, Any]] = Field(
            default_factory=list,
            description=(
                "List of 1-12 patch objects. Each object requires 'path' (str), 'expected_sha256' (str), "
                "'old_text' (str), and 'new_text' (str), with optional 'start_line' (int >= 0). "
                "Multiple patches on the same file in one batch may reuse its initial sha256."
                " Optional per-item check_syntax=false permits intermediate Python/JSON states; enable it on the final edit."
            ),
        ),
        stop_on_error: bool = False,
        check_syntax: bool = True,
    ) -> dict[str, Any]:
        """Apply up to 12 patches sequentially (partial success possible), chaining same-file hashes. Per-item check_syntax=false skips intermediate Python/JSON checks; enable the final edit. Unlike batch, preview always checks syntax and accepts only its four required edit fields."""
        return _ok(
            workspace_fs.patch_text_batch(
                cfg,
                patches=patches,
                stop_on_error=stop_on_error,
                check_syntax=check_syntax,
            )
        )

    @_tool(
        name="workspace_search",
        title="Search Workspace Files",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_search(
        query: str,
        path: str = ".",
        glob_pattern: str = "*",
        case_sensitive: bool = False,
        max_matches: int = 50,
    ) -> dict[str, Any]:
        """Search text files inside the active directory or any allowlisted root for matching lines."""
        return _ok(
            workspace_fs.search_text(
                cfg,
                query,
                path=path,
                glob_pattern=glob_pattern,
                case_sensitive=case_sensitive,
                max_matches=max_matches,
            )
        )

    @_tool(
        name="workspace_delete",
        title="Move Workspace File to Recycle Bin",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def workspace_delete(
        path: str,
        mode: str = "preview",
        confirmation_token: str = "",
    ) -> dict[str, Any]:
        """Two-step safe delete of a single regular file into Windows Recycle Bin (first mode='preview', then mode='trash' with confirmation_token)."""
        return _ok(
            workspace_fs.delete_entry(
                cfg,
                path,
                mode=mode,
                confirmation_token=confirmation_token,
            )
        )

    @_tool(
        name="git_read",
        title="Read-Only Git Inspection",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def git_read(
        action: str,
        repo_path: str = ".",
        args: list[str] = Field(default_factory=list),
        max_chars: int = 16000,
        timeout_sec: int = 15,
    ) -> dict[str, Any]:
        """Run a read-only Git query (status/log/diff/show/rev-parse/ls-files/grep/blame/branches/remotes/tags/stash_list) inside an allowlisted directory."""
        return _ok(
            git_tools.git_read(
                cfg,
                action=action,
                repo_path=repo_path,
                args=args,
                max_chars=min(max_chars, remote_git_max_chars),
                timeout_sec=timeout_sec,
            )
        )

    @_tool(
        name="skill_list",
        title="List Local Skills",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def skill_list(query: str = "") -> dict[str, Any]:
        """List owner-enabled local skills (name, description, skill_dir, resource_dirs) configured in data/skill_sources.json."""
        return _ok(skills_loader.list_skills(cfg, query=query))

    @_tool(
        name="skill_load",
        title="Load Local Skill Package",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def skill_load(
        name: str,
        include_file_list: bool = True,
        max_chars: int = 48000,
    ) -> dict[str, Any]:
        """Load a local skill's full SKILL.md and absolute paths to its companion references/, assets/ templates, and scripts/."""
        return _ok(
            skills_loader.load_skill(
                cfg,
                name=name,
                include_file_list=include_file_list,
                max_chars=min(max_chars, remote_skill_max_chars),
            )
        )

    @_tool(
        name="spec_handoff",
        title="Write Spec Handoff",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def spec_handoff(
        title: str,
        target_repo: str,
        content: str,
        slug: str = "",
        base_commit: str = "",
        base_branch: str = "",
        notify: bool = True,
    ) -> dict[str, Any]:
        """Write a distilled handoff spec into workspace/inbox/spec-<date>-<slug>.md, update workspace/inbox/LATEST_SPEC.json, auto-probe Git base_commit/branch, and optionally send a Windows Toast notification."""
        return _ok(
            spec_handoff_mod.write_spec_handoff(
                cfg,
                title=title,
                target_repo=target_repo,
                content=content,
                slug=slug,
                base_commit=base_commit,
                base_branch=base_branch,
                notify=notify and include_scheduler_and_notify,
            )
        )

    @_tool(
        name="spec_status",
        title="Read Latest Spec Handoff Status",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def spec_status(include_spec_content: bool = False) -> dict[str, Any]:
        """Read workspace/inbox/LATEST_SPEC.json status, completion receipt (changed_files, verification_summary), and live Git drift."""
        return _ok(
            spec_handoff_mod.read_spec_status(
                cfg,
                include_spec_content=include_spec_content,
            )
        )

    @_tool(
        name="task_create",
        title="Create Task",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def task_create(
        title: str,
        goal: str,
        steps: list[str] = Field(default_factory=list),
        priority: str = "normal",
    ) -> dict[str, Any]:
        """Create a persistent task on the task board with optional ordered steps."""
        return _ok(
            task_board.create_task(
                cfg,
                title=title,
                goal=goal,
                steps=steps or None,
                priority=priority,
            )
        )

    @_tool(
        name="task_list",
        title="List Tasks",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def task_list(status: str = "", limit: int = 50) -> dict[str, Any]:
        """List tasks from the persistent task board, optionally filtered by status."""
        return _ok(task_board.list_tasks(cfg, status=status or None, limit=limit))

    @_tool(
        name="task_get",
        title="Get Task Detail",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def task_get(task_id: str) -> dict[str, Any]:
        """Get full details for a task, including steps, command runs, and artifacts."""
        return _ok(task_board.get_task(cfg, task_id))

    @_tool(
        name="task_update_step",
        title="Update Task Step",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def task_update_step(
        task_id: str,
        step_index: int,
        status: str,
        note: str = "",
    ) -> dict[str, Any]:
        """Update a task step (pending/in_progress/done/failed/skipped) and sync task state."""
        return _ok(
            task_board.update_step(
                cfg,
                task_id=task_id,
                step_index=step_index,
                status=status,
                note=note,
            )
        )

    @_tool(
        name="task_update_status",
        title="Update Task Status",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def task_update_status(
        task_id: str,
        status: str,
        summary: str = "",
    ) -> dict[str, Any]:
        """Explicitly update overall task status (pending/in_progress/completed/failed/cancelled)."""
        return _ok(
            task_board.update_task_status(
                cfg,
                task_id=task_id,
                status=status,
                summary=summary if summary != "" else None,
            )
        )

    @_tool(
        name="task_archive_artifact",
        title="Archive Task Artifact",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def task_archive_artifact(
        task_id: str,
        source_path: str,
        title: str = "",
        description: str = "",
    ) -> dict[str, Any]:
        """Archive a workspace deliverable file into workspace/artifacts/<task_id>/."""
        return _ok(
            task_board.archive_artifact(
                cfg,
                task_id=task_id,
                source_path=source_path,
                title=title,
                description=description,
            )
        )

    @_tool(
        name="run_command_task",
        title="Run Workspace Command",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def run_command_task(
        command: str,
        shell: str = "powershell",
        cwd: str = ".",
        task_id: str = "",
        background: bool = False,
        timeout_sec: int = 60,
    ) -> dict[str, Any]:
        """Execute a controlled PowerShell, Python, or CMD command inside the workspace."""
        return _ok(
            command_runner.start_or_run(
                cfg,
                command=command,
                shell=shell,
                cwd=cwd,
                task_id=task_id or None,
                background=background,
                timeout_sec=timeout_sec,
                auto_background_sec=remote_auto_bg_sec,
            )
        )

    @_tool(
        name="run_status",
        title="Get Run Status & Logs",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def run_status(run_id: str, tail_lines: int = 80) -> dict[str, Any]:
        """Check status, exit code, and trailing log output for a command run."""
        return _ok(command_runner.get_run_status(cfg, run_id, tail_lines=tail_lines))

    @_tool(
        name="run_cancel",
        title="Cancel Background Run",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )
    def run_cancel(run_id: str) -> dict[str, Any]:
        """Terminate a running background command process tree and mark it cancelled."""
        return _ok(command_runner.cancel_run(cfg, run_id))

    if include_scheduler_and_notify and not startup_read_only:
        @_tool(
            name="schedule_create",
            title="Create Scheduled Task",
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            structured_output=False,
        )
        def schedule_create(
            name: str,
            mode: str,
            payload: str,
            trigger_type: str,
            trigger_spec: str,
            task_id: str = "",
            register_windows_scheduler: bool = True,
        ) -> dict[str, Any]:
            """Create a scheduled command or headless Gemini Task Mode job in Windows Task Scheduler."""
            return _ok(
                scheduler.create_scheduled_task(
                    cfg,
                    name=name,
                    mode=mode,
                    payload=payload,
                    trigger_type=trigger_type,
                    trigger_spec=trigger_spec,
                    task_id=task_id or None,
                    register_windows_scheduler=register_windows_scheduler,
                )
            )

        @_tool(
            name="schedule_list",
            title="List Scheduled Tasks",
            annotations=ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
            structured_output=False,
        )
        def schedule_list() -> dict[str, Any]:
            """List scheduled workspace jobs and their live Windows Task Scheduler status."""
            return _ok(scheduler.list_scheduled_tasks(cfg))

        @_tool(
            name="schedule_delete",
            title="Delete Scheduled Task",
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            structured_output=False,
        )
        def schedule_delete(schedule_id: str) -> dict[str, Any]:
            """Delete a scheduled job by ID or name from Windows Task Scheduler and the database."""
            return _ok(scheduler.delete_scheduled_task(cfg, schedule_id))

        @_tool(
            name="schedule_run_now",
            title="Run Scheduled Task Now",
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            structured_output=False,
        )
        def schedule_run_now(schedule_id: str, background: bool = False) -> dict[str, Any]:
            """Trigger a saved scheduled task immediately and track its run log."""
            return _ok(scheduler.run_schedule_now(cfg, schedule_id, background=background))

        @_tool(
            name="schedule_daemon",
            title="Manage Local Scheduler Daemon",
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            structured_output=False,
        )
        def schedule_daemon(action: str = "status") -> dict[str, Any]:
            """Check, start, or stop the unprivileged background scheduler daemon (status/start/stop)."""
            return _ok(scheduler.control_scheduler_daemon(cfg, action))

        @_tool(
            name="windows_notify",
            title="Send Windows Notification",
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
            structured_output=False,
        )
        def windows_notify(title: str, message: str) -> dict[str, Any]:
            """Send a native Windows desktop notification when a task finishes or needs attention."""
            return _ok(scheduler.send_windows_notification(title, message))

    @mcp.resource(
        "workspace://overview",
        name="Workspace Overview",
        description="Live snapshot of workspace directories, tasks, and scheduled jobs.",
        mime_type="application/json",
    )
    def resource_overview() -> str:
        eff_profile = get_effective_exec_profile(cfg)
        tasks_summary = task_board.list_tasks(cfg, limit=20)
        if include_scheduler_and_notify and eff_profile != "read_only":
            schedules_summary = scheduler.list_scheduled_tasks(cfg)
        else:
            schedules_summary = {"count": 0, "disabled": True, "schedules": []}
        roots_info = workspace_fs.list_allowed_roots_info(cfg)
        overview = {
            "workspace_root": str(cfg.workspace_root),
            "active_dir": roots_info["active_dir"],
            "active_context": roots_info["active_context"],
            "allowed_roots": roots_info["roots"],
            "exec_mode": cfg.exec_mode,
            "exec_profile": eff_profile,
            "tasks": tasks_summary,
            "schedules": schedules_summary,
        }
        return json.dumps(overview, ensure_ascii=False, indent=2)

    @mcp.prompt(
        name="start_task_mode",
        title="Start Windows Task Mode",
        description="Structured prompt template to execute a multi-step goal inside Gemini Task Workspace.",
    )
    def start_task_mode(goal: str) -> str:
        if startup_read_only or get_effective_exec_profile(cfg) == "read_only":
            return (
                f"请以 read_only 任务模式完成目标：{goal}\n"
                "仅使用已发布的 workspace_code_pack / workspace_read / workspace_list / git_read 等只读工具；"
                "在对话中记录进度，不调用 task_create、写工具、命令、调度或产物归档。"
                "code_pack 截断时按 next_action 收窄范围，单文件切片按 slice.end_line + 1 翻页。"
            )
        return (
            "请在 Gemini Task Workspace 中以「任务模式」完成以下目标：\n"
            f"{goal}\n\n"
            "执行要求：\n"
            "1. 若目标要求严格只读，只用已发布的只读工具并在对话中记录进度，跳过以下写操作；否则先调用 `task_create` 创建任务并拆解清晰步骤；\n"
            "2. 每完成一步及时调用 `task_update_step` 更新进度；\n"
            "3. 文件操作仅使用 `workspace_*` 与 `git_read` 工具限制在工作区沙箱内，优先用 `workspace_patch` 精准修改；耗时命令用 `run_command_task(background=true)` 配合 `run_status` 跟踪；\n"
            "4. 最终交付物用 `task_archive_artifact` 归档。"
        )

    return mcp


def build_stdio_server() -> MCPServer:
    cfg = ensure_layout(load_config())
    task_board.init_db(cfg)
    server = MCPServer(
        name="gemini-task-workspace",
        title="Gemini Task Workspace",
        description=SERVER_DESCRIPTION,
        instructions=SERVER_INSTRUCTIONS,
        version=SERVER_VERSION,
    )
    return register_workspace_capabilities(server, cfg, include_scheduler_and_notify=True)


if __name__ == "__main__":
    build_stdio_server().run(transport="stdio")

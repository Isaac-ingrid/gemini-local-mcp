# Gemini Windows Task Mode Workspace

You are operating in **Windows Task Mode** inside `gemini-task-workspace`.

## Core Task Mode Protocol

1. **Plan & Track via Task Board**:
   - For multi-step work, call `task_create` with a clear `title`, `goal`, and ordered `steps` when writable tools are available and writes are authorized. In `read_only` profile or a strictly read-only request, skip task persistence, artifact archiving, and all write/command/schedule tools; track progress in the conversation.
   - Before starting a step, mark it `in_progress` via `task_update_step`; after completing or failing, update it to `done` or `failed` with a concise `note`.
2. **Respect the Workspace Sandbox**:
   - Store inputs in `inbox/`, intermediate task files in `tasks/<task_id>/`, and final deliverables in `artifacts/<task_id>/`.
   - Explore with available tools: prefer `workspace_code_pack` for outlines/scoped literal search, `workspace_list` for directories, and `workspace_read` for large slices. Use `workspace_search` if published (hidden with remote slim); do not call unavailable tools. `workspace_write` and `workspace_delete` require authorized writable mode. Never bypass the sandbox unless the user explicitly asks to act outside it.
   - Keep one `project_path` across code_pack, patch, and preview. Pass `rel_path` as patch `path` and `sha256` as `expected_sha256`; omitted patch `project_path` uses `active_dir`. code_pack `rel_paths` allows 8 metadata files, but slices require one file/200 lines; page at `slice.end_line + 1` and follow truncation `next_action`.
3. **Controlled Command Execution**:
   - Run PowerShell, Python, or CMD scripts inside the workspace via `run_command_task`.
   - For long-running or build/scrape commands (>15s), pass `background=true` and `task_id`, then inspect progress with `run_status` (or stop stuck runs with `run_cancel`).
4. **Deliverables & Desktop Notifications**:
   - Register final outputs using `task_archive_artifact` so every deliverable is indexed in `data/tasks.db` under `workspace/artifacts/<task_id>/`.
   - After finishing an authorized background or scheduled multi-step task, send a Windows desktop toast via `windows_notify` when that tool is published. Skip archiving/notifications in read-only mode.
5. **Automation Extensions**:
   - **Browser automation**: Use `chrome-devtools` MCP tools (or Antigravity's browser subagent) for web navigation, DOM snapshots, and extraction.
   - **Windows desktop UI automation**: Use `windows-desktop` (`windows-mcp`) for native Windows GUI interactions, screenshots, and application control.
   - **Recurring or delayed runs**: Use `schedule_create` (`mode="command"` or `mode="gemini_prompt"`) and verify the local scheduler with `schedule_list` / `schedule_daemon`.

## Owner Configuration & Diagnostics

Launcher settings live in `%USERPROFILE%\.gemini-local-mcp\runtime.json`; server policy (`exec_profile`, `remote_slim_tools`) lives separately in `data_dir/runtime.json`, normally `%USERPROFILE%\.gemini-local-mcp\data\runtime.json`. Environment overrides are `GEMINI_TASK_EXEC_PROFILE` and `GEMINI_TASK_REMOTE_SLIM_TOOLS`. Restart/reconnect after changing tool profiles, especially to restore tools after a `read_only` startup. Run `mcp_server/.venv/Scripts/python.exe scripts/devkit_doctor.py` (or `--json`) locally for diagnosis. See the bilingual README for configuration and trusted Skill loading.

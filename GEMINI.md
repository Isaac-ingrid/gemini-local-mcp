# Gemini Windows Task Mode Workspace

You are operating in **Windows Task Mode** inside `gemini-task-workspace`.

## Core Task Mode Protocol

1. **Plan & Track via Task Board**:
   - For any multi-step request, call `task_create` first with a clear `title`, `goal`, and ordered `steps`.
   - Before starting a step, mark it `in_progress` via `task_update_step`; after completing or failing, update it to `done` or `failed` with a concise `note`.
2. **Respect the Workspace Sandbox**:
   - Store inputs in `inbox/`, intermediate task files in `tasks/<task_id>/`, and final deliverables in `artifacts/<task_id>/`.
   - Use `workspace_list`, `workspace_read`, `workspace_write`, `workspace_search`, and `workspace_delete` for workspace files. Never bypass the sandbox unless the user explicitly asks to act outside it.
3. **Controlled Command Execution**:
   - Run PowerShell, Python, or CMD scripts inside the workspace via `run_command_task`.
   - For long-running or build/scrape commands (>15s), pass `background=true` and `task_id`, then inspect progress with `run_status` (or stop stuck runs with `run_cancel`).
4. **Deliverables & Desktop Notifications**:
   - Register final outputs using `task_archive_artifact` so every deliverable is indexed in `data/tasks.db` under `workspace/artifacts/<task_id>/`.
   - After finishing a background or scheduled multi-step task, send a Windows desktop toast via `windows_notify`.
5. **Automation Extensions**:
   - **Browser automation**: Use `chrome-devtools` MCP tools (or Antigravity's browser subagent) for web navigation, DOM snapshots, and extraction.
   - **Windows desktop UI automation**: Use `windows-desktop` (`windows-mcp`) for native Windows GUI interactions, screenshots, and application control.
   - **Recurring or delayed runs**: Use `schedule_create` (`mode="command"` or `mode="gemini_prompt"`) and verify the local scheduler with `schedule_list` / `schedule_daemon`.

---
name: task-mode
description: >-
  Run structured multi-step autonomous tasks on Windows using the task-workspace,
  windows-desktop, and chrome-devtools MCP servers. Activate whenever the user
  asks to run a task in Task Mode, schedule recurring Gemini jobs, automate
  Windows/browser workflows, or track background execution and artifacts.
---

# Windows Task Mode Workflow

Use this runbook to execute complex user requests reliably inside `gemini-task-workspace`.

## 1. Initialize the Task

1. Call `task_create(title, goal, steps, priority)` to persist the task and create `workspace/tasks/<task_id>/` and `workspace/artifacts/<task_id>/`.
2. Check `workspace_list(path="inbox")` if the user placed reference files in the workspace inbox.

## 2. Execute Step by Step

For each step in the task checklist:

1. Call `task_update_step(task_id, step_index, status="in_progress")`.
2. Choose the appropriate MCP capability:
   - **Workspace files**: `workspace_read`, `workspace_write`, `workspace_search`, `workspace_list`.
   - **Local scripts / builds / data processing**: `run_command_task(command, shell="powershell"|"python"|"cmd", task_id=task_id, background=...)`.
     - For background jobs (`background=true`), poll `run_status(run_id)` until `status` leaves `"running"`. Use `run_cancel(run_id)` to abort stuck jobs.
   - **Web extraction / web apps**: `chrome-devtools` MCP (`new_page`, `navigate_page`, `take_snapshot`, `click`, `fill`, `evaluate_script`).
   - **Windows desktop apps**: `windows-desktop` MCP (`windows-mcp`) tools for native Windows UI control.
3. Update the step via `task_update_step(task_id, step_index, status="done", note="...")` (or `"failed"` with diagnostics).

## 3. Schedule Recurring or Deferred Tasks

To run a PowerShell command or headless Gemini Task Mode prompt on a schedule:

1. Call `schedule_create`:
   - `mode="command"` for deterministic PowerShell scripts, or `mode="gemini_prompt"` to invoke headless `gemini -p "<prompt>" --approval-mode auto_edit`.
   - `trigger_type`: `"once"` (`"HH:MM"`), `"daily"` (`"HH:MM"`), `"weekly"` (`"MON,FRI 09:00"`), or `"interval_minutes"` (`"30"`).
2. If Windows Task Scheduler denies registration due to non-elevated UAC permissions, the server automatically saves the job to the local unprivileged daemon (`local_daemon`) and starts `schedule_daemon` so triggers still fire while your session is active, and also returns the exact elevated `schtasks` command if you later wish to register it as Administrator.
3. Call `schedule_run_now(schedule_id)` to verify the scheduled script immediately.

## 4. Archive & Notify

1. Save deliverables under `workspace/tasks/<task_id>/` or `workspace/artifacts/<task_id>/` and register them with `task_archive_artifact(task_id, source_path, title, description)`.
2. Call `task_update_status(task_id, status="completed", summary="...")` if needed.
3. Call `windows_notify(title, message)` to display a native Windows desktop notification when a long-running task finishes.

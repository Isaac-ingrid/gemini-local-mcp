# Workspace Agent Guidelines

Follow the **Windows Task Mode** workflow defined in [GEMINI.md](./GEMINI.md):

- Track multi-step tasks persistently through `task_create`, `task_update_step`, and `task_archive_artifact` (`task-workspace` MCP server).
- Constrain task file I/O to `workspace/` via `workspace_*` tools.
- Use `run_command_task(background=true)` + `run_status` for long-running scripts and `windows_notify` to notify the user on completion.
- Pair `windows-desktop` for Windows UI automation and `chrome-devtools` for browser tasks when needed.

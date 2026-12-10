# Workspace Agent Guidelines

Follow the **Windows Task Mode** workflow defined in [GEMINI.md](./GEMINI.md):

- Track authorized writable multi-step tasks through `task_create`, `task_update_step`, and `task_archive_artifact` when published. In `read_only` profile or a strictly read-only request, skip persistence and all write/command/schedule tools; track progress in chat.
- Constrain task file I/O to `workspace/` via `workspace_*` tools.
- Use `run_command_task(background=true)` + `run_status` for long-running scripts and `windows_notify` to notify the user on completion.
- Pair `windows-desktop` for Windows UI automation and `chrome-devtools` for browser tasks when needed.
- Choose exploration tools from the published list: `workspace_code_pack` for scoped search/outlines, `workspace_list` for directories, `workspace_read` for large slices, and `workspace_search` when available (hidden in remote slim). Follow code_pack truncation guidance and retain the same `project_path` when handing `rel_path`/`sha256` to patch as `path`/`expected_sha256`.
- Owner policy belongs in `data_dir/runtime.json`, separately from launcher `runtime.json`; see README for profile restart rules and `scripts/devkit_doctor.py` diagnostics.

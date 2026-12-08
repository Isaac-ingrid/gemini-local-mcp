# gemini-local-mcp

Local Windows MCP workspace for **Gemini App** (Web / Mobile via Streamable HTTP + OAuth 2.1 + Cloudflare Named Tunnel), **Antigravity**, and **Gemini CLI** (Stdio) — keeping **100% of code, compute, SQLite state, and OAuth credentials strictly on your local Windows machine**.

让 **Gemini App（网页 / 手机端）**、**Antigravity** 与 **Gemini CLI** 安全、可控地操作本机 Windows 项目目录、代码文件、Git 仓库、终端命令与本地 `SKILL.md` 技能包。

## Key Capabilities

- **Local-Only Code & Credentials**：MCP 服务端仅监听本机回环 `127.0.0.1:18865`，不开放任何入站端口；通过 Cloudflare Named Tunnel 纯出站提供 HTTPS `/mcp` 入口。运行时私密状态（OAuth 令牌、口令、隧道 Token、SQLite）与源码仓库物理分离，默认存放在 `%USERPROFILE%\.gemini-local-mcp\`。
- **OAuth 2.1 + PKCE (`S256`) + RFC 7591 DCR**：严格校验 Google OAuth 回调域名白名单，本地授权页受 CSRF + PBKDF2-HMAC-SHA256 管理员口令（5 次错误锁定 60 秒）保护，令牌哈希落盘并支持一键紧急吊销。
- **Allowlisted Multi-Root Sandbox**：通过本机只读配置 `allowed_roots.json` 授权多个项目根目录（实时读取免重启），支持对话内直接传绝对路径或调用 `workspace_set_dir` 动态切换；硬性隔离 `data/` 敏感目录、盘符根目录与 Windows 系统目录。
- **Safe Code Editing & Deletion**：
  - `workspace_read` 返回文件 `sha256`；`workspace_patch` 支持 `expected_sha256` 乐观锁、唯一匹配与同目录临时文件原子替换；
  - `workspace_delete` 禁用永久硬删，采用 **180 秒一次性确认令牌 + 零依赖 Win32 `SHFileOperationW` 移入 Windows 回收站**（含硬链接回滚保护），拒绝删除目录、符号链接及 `.git`。
- **Read-Only Git & Hardened Command Execution**：
  - `git_read` 仅执行只读 Git 查询（免壳解析、`GIT_TERMINAL_PROMPT=0`、拦截 `-c`/`--git-dir`/`--upload-pack`/`file://` 等注入参数）；
  - `run_command_task` 采用最小白名单环境变量、扩充 PowerShell/CMD 高危命令拦截、以及纯 `ctypes` Win32 **Job Object（`KILL_ON_JOB_CLOSE`）** 进程树隔离。
- **Local `SKILL.md` Package Loader**：通过 `skill_sources.json` 渐进式发现本机技能包，`skill_list` 仅返回摘要，`skill_load` 返回完整 `SKILL.md` 及同目录 `references/`、`assets/`（HTML/SVG 模板）、`scripts/` 的绝对路径清单。
- **Persistent Task Board & Scheduler**：内置 SQLite 任务板（`task_*`）、产物归档、Windows 计划任务（含非管理员本地守护进程回退）与原生桌面 Toast 通知。

## Architecture & Directory Layout

```text
gemini-local-mcp/                       # Pure source repository (safe for GitHub)
├── mcp_server/
│   ├── server.py                       # Shared 27 MCP tools + Stdio entrypoint
│   ├── remote_server.py                # Streamable HTTP (/mcp) + OAuth 2.1 endpoints
│   ├── remote_auth.py                  # SQLite OAuth 2.1 / PKCE / DCR / Owner Passcode
│   ├── manage_remote.py                # Local owner CLI (init / status / rotate-passcode / revoke-all)
│   ├── config.py                       # Separated runtime state & allowlisted roots loader
│   ├── workspace_fs.py                 # Sandbox FS, SHA-256 atomic patching, two-step delete
│   ├── windows_recycle.py              # Zero-dependency Win32 SHFileOperationW + hardlink rollback
│   ├── git_tools.py                    # Read-only Git inspection with flag injection guards
│   ├── skills_loader.py                # Local SKILL.md progressive discovery & companion file map
│   ├── command_runner.py               # Minimal-env runner, blocklist, Win32 Job Object isolation
│   ├── run_worker.py                   # Detached background worker with Job Object cleanup
│   ├── task_board.py                   # SQLite task board & artifact archiver
│   ├── scheduler.py / schedule_daemon.py
│   └── tests/                          # Unit + Stdio E2E + Remote OAuth 2.1 Streamable HTTP E2E
├── scripts/
│   ├── start-gemini-remote.ps1         # One-click launcher (reads ~/.gemini-local-mcp/runtime.json)
│   ├── stop-remote-mcp.ps1             # Stop processes (+ optional -RevokeTokens)
│   └── run_named_cf_stack.py           # Combined local MCP + cloudflared supervisor
├── examples/                           # Sanitized config templates (runtime / allowed_roots / skill_sources)
├── docs/                               # Design & upgrade notes
└── .agents/skills/task-mode/SKILL.md

%USERPROFILE%\.gemini-local-mcp\        # Local private state (NEVER committed to Git)
├── runtime.json                        # Your public_url, port, protocol, paths
├── bin\cloudflared.exe                 # Standalone Cloudflare Tunnel binary
├── data\                               # oauth.db, owner_credentials.json, cf_tunnel_token.txt,
│                                       # tasks.db, allowed_roots.json, skill_sources.json
└── workspace\                          # Default sandbox workspace (inbox / tasks / artifacts / schedules)
```

## MCP Tools (27)

- **Workspace & Multi-Root Sandbox (9)**: `workspace_roots`, `workspace_set_dir`, `workspace_list`, `workspace_read`, `workspace_read_batch`, `workspace_write`, `workspace_patch`, `workspace_search`, `workspace_delete`
- **Read-Only Git (1)**: `git_read`
- **Local Skills Loader (2)**: `skill_list`, `skill_load`
- **Task Board & Artifacts (6)**: `task_create`, `task_list`, `task_get`, `task_update_step`, `task_update_status`, `task_archive_artifact`
- **Controlled Command Runner (3)**: `run_command_task`, `run_status`, `run_cancel`
- **Scheduler & Notifications (6)**: `schedule_create`, `schedule_list`, `schedule_delete`, `schedule_run_now`, `schedule_daemon`, `windows_notify`

> All 27 tools enforce Gemini App strict MCP schema compatibility: `structured_output=False` (no `outputSchema`), zero `anyOf`/`null` union types, and explicit `ToolAnnotations`.

## Quick Start (Windows + Gemini App)

### 1. Install Dependencies

Requires Python 3.10+ (tested on Python 3.14) and [`uv`](https://docs.astral.sh/uv/):

```powershell
cd mcp_server
uv sync
```

### 2. Prepare Private State Directory (`~/.gemini-local-mcp`)

Keep private credentials outside your code directories:

```powershell
$state = Join-Path $env:USERPROFILE ".gemini-local-mcp"
New-Item -ItemType Directory -Force "$state\data", "$state\workspace", "$state\bin" | Out-Null
Copy-Item .\examples\runtime.example.json "$state\runtime.json"
Copy-Item .\examples\allowed_roots.example.json "$state\data\allowed_roots.json"
Copy-Item .\examples\skill_sources.example.json "$state\data\skill_sources.json"
```

1. Download official `cloudflared-windows-amd64.exe` into `%USERPROFILE%\.gemini-local-mcp\bin\cloudflared.exe`.
2. Create a Cloudflare Named Tunnel routing `https://mcp.example.com` → `http://127.0.0.1:18865`, and save the Tunnel Token into `%USERPROFILE%\.gemini-local-mcp\data\cf_tunnel_token.txt`.
3. Update `%USERPROFILE%\.gemini-local-mcp\runtime.json` with your `public_url` and local paths.

### 3. Start / Stop

```powershell
# Start local MCP + Cloudflare Named Tunnel (Ctrl+C stops both cleanly)
.\scripts\start-gemini-remote.ps1

# Stop running processes
.\scripts\stop-remote-mcp.ps1

# Emergency stop + immediately revoke all issued OAuth tokens
.\scripts\stop-remote-mcp.ps1 -RevokeTokens

# Inspect status or rotate Owner Passcode
.\mcp_server\.venv\Scripts\python.exe .\mcp_server\manage_remote.py status
.\mcp_server\.venv\Scripts\python.exe .\mcp_server\manage_remote.py rotate-passcode
```

### 4. Connect in Gemini App

1. Open `https://gemini.google.com` → **Settings → Connected Apps → Add a custom app** and enter `https://mcp.example.com/mcp`.
2. On the local OAuth consent page, enter the `owner_passcode` generated in `%USERPROFILE%\.gemini-local-mcp\data\owner_credentials.json`.
3. In **`Chat` mode** (not cloud `Task` mode), type `@` and select **`Gemini Task Workspace`**.
4. Optional: Open `https://gemini.google.com/devmode` → **Tool schemas → Sync schema** to verify all `27 / 27 tools`, and mark trusted read-only tools as **Always allow** under Connected Apps permissions.

## Run Tests

```powershell
cd mcp_server
.\.venv\Scripts\python.exe -m pytest -v
```

## License

[MIT](LICENSE)

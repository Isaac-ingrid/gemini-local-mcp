# gemini-local-mcp

English | [简体中文](./README.zh-CN.md)

A local-first Windows MCP server that connects **Gemini App** (Web and Mobile), **Antigravity**, and **Gemini CLI** to allowlisted local project folders. Source code, command execution, SQLite task state, and OAuth 2.1 keys remain on your Windows machine, exposed remotely only through an outbound tunnel or reverse proxy (such as Cloudflare Tunnel or Tailscale Funnel), or used locally over Stdio.

[Quick Start](#quick-start) · [Architecture](#how-it-works) · [Security Boundaries](#security-boundaries) · [Tools (35)](#tool-reference) · [Local Skills](#local-skills-loader) · [Operations](#operations--rollback)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/en/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/en/hero-light.svg">
    <img src="./assets/readme/en/hero-light.svg" width="100%" alt="gemini-local-mcp overview: local Windows MCP server on 127.0.0.1:18865 with 35 guarded tools, OAuth 2.1, allowlisted roots, SHA-256 patching, Recycle Bin deletion, read-only Git, and SKILL.md package loading">
  </picture>
</p>

## When to Use (and Non-Goals)

- **Use this when:** you run Windows and want Gemini App (Web or Mobile) to explore code, apply SHA-256 locked patches, query Git, load trusted `SKILL.md` packs, or run commands inside allowlisted folders without moving code to a VPS or relying on browser DOM extensions.
- **Multi-client parity:** one local server and SQLite task board serves **Gemini App** (Streamable HTTP), **Antigravity** (Stdio), and **Gemini CLI** (Stdio).
- **Not a fit for:** macOS/Linux-only workstations (Recycle Bin `SHFileOperationW`, Win32 Job Objects, ACL checks, and Toast notifications are Windows-specific), or multi-tenant public sandboxes (this server is designed for a single self-hosted owner).

> [!IMPORTANT]
> **Gemini App Mode Requirement:** Custom Connected Apps (MCP) attach in Gemini's **Chat** mode via `@Gemini Task Workspace`. Gemini's cloud-sandbox **Task** mode does not mount personal custom MCP servers on Windows.

## Everyday Workflows

- **Direct execution in Gemini Web (default):** For code exploration (`workspace_code_pack`), Git inspection, reviews, small edits, or running tests, message `@Gemini Task Workspace` directly. Mention any registered local skill by name (for example: `use senior-code-audit to review D:\project\app`).
- **Advisory mode + local `/spec-run` (for heavy refactors):** For large multi-file refactors where long Web Chat turns get slow, start with `@Gemini Task Workspace spec mode: plan <feature> in D:\project\app`. Gemini stays read-only, writes `workspace\inbox\LATEST_SPEC.json` via `spec_handoff`, and pops a Windows Toast; run `/spec-run` in local Antigravity to execute ([handoff guide](./docs/web-to-local-spec-handoff.md)).

## Quick Start

**Prerequisites:** Windows 10/11 (verified on Windows 11 + Python 3.14), **Python 3.11+**, and [`uv`](https://docs.astral.sh/uv/). **No custom domain or Cloudflare account is required to start.** Only Gemini App remote mode needs an HTTPS (port 443) endpoint—a free quick tunnel, Tailscale Funnel, or your own domain all work.

### Option A: Install with an AI Coding Agent

Paste this into **Antigravity**, **Claude Code**, **Codex**, **Gemini CLI**, or **Cursor** on Windows:

```text
Follow the README of https://github.com/Isaac-ingrid/gemini-local-mcp to install, test, and configure it on this Windows machine (ask me first which access mode I want—zero-domain Quick Tunnel, Tailscale Funnel / custom HTTPS proxy, Cloudflare Named Tunnel, or local Stdio only—plus my install path and project folders).
Keep all private state outside the repo and never echo raw tokens or passcodes in chat.
```

### Choose Your Access Mode

| Mode | Domain / Account Needed | How It Connects | Best For |
| :--- | :--- | :--- | :--- |
| **Zero-domain quick trial (Gemini App)** | None (only `cloudflared.exe`) | `scripts/run_cf_stack.py` issues a free `https://<random>.trycloudflare.com/mcp` URL | Trying Gemini App in 2 minutes (URL changes on restart) |
| **Zero-domain fixed URL (no Cloudflare)** | Free **Tailscale Funnel** (`*.ts.net`), **ngrok**, or Nginx/Caddy/frp | Forward HTTPS 443 -> `http://127.0.0.1:18865`, run `remote_server.py --public-url https://<your-url>` | Fixed HTTPS URL without buying a domain or using Cloudflare |
| **Permanent custom domain (Gemini App)** | Budget 6–8 digit `.xyz` domain (~\$1/yr) + free Cloudflare Named Tunnel | `scripts/start-gemini-remote.ps1` reading `%USERPROFILE%\.gemini-local-mcp\runtime.json` ([guide](./docs/custom-domain-cloudflare-tunnel.md)) | Daily long-term use with a stable URL |
| **Local Stdio (Antigravity / Gemini CLI / Cursor)** | None (no tunnel, no OAuth) | Point your MCP client to `mcp_server/server.py` | Local desktop agents sharing all 35 tools |

### Option B: Manual Setup

#### 1. Install dependencies and run local verification

```powershell
cd mcp_server
uv sync
.\.venv\Scripts\python.exe -m pytest -q -k "not recycle and not daemon"
cd ..
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py
```

**Done when:** non-destructive tests pass across the core, hardening, `code_intel`, `patch_plan`, recovery-matrix, `readonly_db`, ACL, and `doctor` suites (`87+` tests on Windows; drop `-k` to include Recycle Bin and scheduler-daemon tests), and `devkit_doctor.py` prints `Overall status: PASS` with zero schema violations (`35` standard / `33` slim tools).

#### 2. Separate private state from source code

Keep OAuth databases, passcodes, server policy, and tunnel tokens outside your repositories so allowlisting a project root never exposes credentials:

```powershell
$state = Join-Path $env:USERPROFILE ".gemini-local-mcp"
New-Item -ItemType Directory -Force "$state\data", "$state\workspace", "$state\bin" | Out-Null
Copy-Item .\examples\allowed_roots.example.json "$state\data\allowed_roots.json"
Copy-Item .\examples\skill_sources.example.json "$state\data\skill_sources.json"
Copy-Item .\examples\server-policy.example.json "$state\data\runtime.json"
```

Edit `%USERPROFILE%\.gemini-local-mcp\data\allowed_roots.json` to list the local project folders you want to expose.

#### 3. Start the server (pick one mode) and pair Gemini App

- **Zero-domain quick trial (no Cloudflare account, no domain):** install `cloudflared` (`winget install --id Cloudflare.cloudflared -e` or place `cloudflared.exe` in `%USERPROFILE%\.gemini-local-mcp\bin\`) and run:
  ```powershell
  .\mcp_server\.venv\Scripts\python.exe .\scripts\run_cf_stack.py
  ```
- **Permanent custom domain (Cloudflare Named Tunnel):** follow the [Custom Domain + Cloudflare Tunnel Guide](./docs/custom-domain-cloudflare-tunnel.md), copy `examples\runtime.example.json` to `%USERPROFILE%\.gemini-local-mcp\runtime.json`, save your tunnel token in `data\cf_tunnel_token.txt`, and run:
  ```powershell
  .\scripts\start-gemini-remote.ps1
  ```
- **Tailscale Funnel / ngrok / custom HTTPS reverse proxy:** forward `https://<your-url>` (port 443) to `http://127.0.0.1:18865`, initialize OAuth once (`manage_remote.py --public-url https://<your-url> init`), and start `remote_server.py --host 127.0.0.1 --port 18865 --public-url https://<your-url>`.

1. Open `https://gemini.google.com` -> **Settings** -> **Connected Apps** -> **Add a custom app** and enter `https://<your-url>/mcp`.
2. On the local OAuth consent page, approve with the `owner_passcode` generated in `%USERPROFILE%\.gemini-local-mcp\data\owner_credentials.json`.
3. Switch to **Chat** mode, type `@Gemini Task Workspace`, and ask it to call `workspace_roots`.
4. **(Optional) Configure a dedicated Gemini Gem:** Paste [examples/prompts/gemini-gem-assistant.md](./examples/prompts/gemini-gem-assistant.md) into a custom Gem and adjust your directory list. It pairs with `SERVER_INSTRUCTIONS` and Tampermonkey `v0.5.0` to enforce `workspace_brief`, batched SHA-256 patches, and the `[ALL_DONE]` stop protocol.

**Done when:** `http://127.0.0.1:18865/healthz` returns `{"status":"ok","mode":"remote-streamable-http","version":"0.3.0","tool_count":35}`, `https://gemini.google.com/devmode` lists `35 / 35 tools` (`33` when `remote_slim_tools` is on), and `workspace_brief` returns your allowlisted roots and Git summary.

> [!TIP]
> To reduce repetitive dialogs, open **Connected Apps -> Gemini Task Workspace Remote -> Permissions** and mark trusted read-only tools (`workspace_roots`, `workspace_brief`, `workspace_code_pack`, `workspace_list`, `workspace_read`, `workspace_read_batch`, `git_read`, `skill_list`, `skill_load`, `spec_status`) as **Always allow**, while keeping `run_command_task`, `workspace_patch_commit`, and `workspace_delete` on **Ask every time**.

## How It Works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/en/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/en/architecture-light.svg">
    <img src="./assets/readme/en/architecture-light.svg" width="100%" alt="Three-zone trust boundary diagram: Gemini App connects over Cloudflare Named Tunnel to 127.0.0.1:18865, separating allowlisted project roots from the isolated private data directory">
  </picture>
</p>

- **Zero inbound Windows ports:** `remote_server.py` binds strictly to `127.0.0.1:18865` with DNS rebinding protection (`TransportSecuritySettings`); `cloudflared` opens outbound-only HTTP/2 tunnels to Cloudflare Edge.
- **Physical separation of code and state:** `config.py` resolves `%USERPROFILE%\.gemini-local-mcp\data` outside your repos. All path guards reject `data/`, drive roots, Windows OS directories, ancestor reparse points, and NTFS Alternate Data Streams.
- **Gemini Web schema discipline & lean payloads:** All 35 tools set `structured_output=False` (no `outputSchema`), emit flat schemas with zero `anyOf`/`null`/`$defs`/`$ref`, and carry honest `ToolAnnotations`. Remote HTTP mode caps read/code-pack/Git payloads and auto-backgrounds `run_command_task` after 15s.

## Mitigating Gemini Web `1185` Errors & Confirmation Fatigue

Heavy Gemini Web Chat threads hit three platform constraints: per-turn tool caps, **Error `1185`** (backend session desync/timeout after heavy payloads or long-blocking calls), and UI resets on "Always allow". The repo mitigates them on both sides:

1. **Collapse multi-round calls on the server:** `workspace_brief` replaces 4–5 startup calls; `workspace_code_pack` combines scoped literal/glob search, Python AST & TS outlines, line slices, and raw `sha256` into **1 quota-bounded call**; `workspace_write_batch` and `workspace_patch_batch` pack up to 12 writes or chained edits into **1 call**.
2. **Slim remote payloads & tool list (`remote_mode=True`):** Streamable HTTP mode tightens response caps (`workspace_code_pack` 24 KiB, `workspace_read` 24 KiB, `workspace_read_batch` 24,000 chars, `git_read` 10,000 chars, `skill_load` 24,000 chars). Enabling `remote_slim_tools` also hides `workspace_read_batch` and `workspace_search` (35 -> 33 tools, saving ~1.3 KiB on `tools/list`).
3. **15-second auto-background handoff:** Any foreground `run_command_task` still running at 15s detaches into `run_worker.py` and returns `status: "running"` + `run_id` + trailing log instead of stalling the HTTP request into `1185`.
4. **Optional Tampermonkey helper ([gemini-mcp-auto-approve.user.js](./examples/userscripts/gemini-mcp-auto-approve.user.js)):**
   - Runs under `@sandbox DOM` (enable **Allow User Scripts** on Tampermonkey in `chrome://extensions`), normalizes Gemini's spaced tool names, and auto-clicks `Always allow` on allowlisted tools while **keeping `workspace_delete`, `workspace_set_dir`, and `schedule_*` manual**.
   - Adds three bottom-right pills: **`Scope`** (per-tab path prefix lock showing `[⏸ Scope]` on out-of-scope cards), **`MCP Auto: ON/OFF`**, and optional **`Auto Yes`** (off by default, 10-click cap per chat, stops on `[ALL_DONE]` with `[✓ Done]`, pauses on destructive prompts with `[⏸ Action]`, retries swallowed chips once after 4s).
5. **Multi-tab supervision & QUIC stall fixes:**
   - Run parallel tasks in **separate browser tabs** (`gemini.google.com` pinned active in Chrome/Edge), targeting distinct project folders with absolute paths and per-tab **`Scope`** locks; tab titles surface live badges (`[▶ 2/10]`, `[⏸ Scope]`, `[⏸ Action]`, `[⚠ Stalled]` after 60s, `[✓ Done]`).
   - If streams hang on `"Connecting..."` with `ERR_QUIC_PROTOCOL_ERROR`, disable `chrome://flags/#enable-quic` and relaunch Chrome to force HTTP/2 over TCP. If a turn still stalls, click **Stop (■)**, wait 2s, and resubmit via **Edit** instead of hitting `F5`.

## Security Boundaries

| Layer | Concrete Mechanism | Scope / Limit |
| :--- | :--- | :--- |
| **OAuth 2.1 + PKCE** | RFC 9728 / 8414 discovery, `S256` PKCE, RFC 9207 `iss`, Google-only DCR | PBKDF2-HMAC-SHA256 passcode (5-attempt 60s lockout), hashed tokens, refresh rotation, instant `revoke-all` |
| **Allowlisted Roots, Reparse & Secret Guard** | Live `allowed_roots.json`; `fs_guard.py`, `hardlink_guard.py`, `path_guards.py` | Blocks `../` escapes, ancestor Junctions/symlinks, NTFS ADS, device names, `data/`, `.env*`/private keys (allows `.env.example`), and hardlink aliases to protected files |
| **Atomic & Two-Phase Patching** | Cross-process `write_lock.py`, pinned ancestor handles (`fs_write_guard.py`), `patch_core.py`, `patch_plan.py` | Preserves BOM, local LF/CRLF, and original encoding (`ENCODING_CONFLICT`); runs PEP 263 `.py`/`.json` syntax checks; re-verifies identity + `sha256` before replace/retry; durable `COMMITTING` crash recovery |
| **Two-Step Recycle Bin** | `workspace_delete` requires `mode="preview"` (180s one-time token + stat/SHA bind) then `mode="trash"` | Win32 `SHFileOperationW` (`FOF_ALLOWUNDO \| FOF_WANTNUKEWARNING`) with hardlink rollback; refuses dirs, symlinks, `.git` |
| **Read-Only Git** | `git_read` executes allowlisted subcommands without a shell, with `GIT_TERMINAL_PROMPT=0` and `GIT_OPTIONAL_LOCKS=0` | Blocks `-c`, `-C`, `--config`, `--git-dir`, `--upload-pack`, `file://`, and extra args on ref/stash listings |
| **Command Isolation** | Minimal allowlisted env, PowerShell/CMD blocklist, `win_job.py` (`CREATE_SUSPENDED` -> `AssignProcessToJobObject` -> `ResumeThread`) | Prevents grandchild escape before Job binding; terminates process tree on close/timeout; runs under your Windows user account |
| **Fail-Closed `read_only` Profile** | Owner-managed `data/runtime.json` (`exec_profile="read_only"`), `tool_registry.py`, `readonly_db.py` | Hides/blocks writes, commands, schedules, and task mutations; queries SQLite + committed WAL in memory with zero disk writes; unreadable/invalid policy fails closed to `read_only` |

## Local Skills Loader

Agent skills often bundle `references/`, `assets/`, and `scripts/` alongside `SKILL.md`. Register trusted directories once in `%USERPROFILE%\.gemini-local-mcp\data\skill_sources.json` ([example](./examples/skill_sources.example.json)):

1. **`skill_list(query="")`** scans configured directories live (no restart) and returns compact metadata (`name`, `description`, `skill_dir`, `resource_dirs`).
2. **`skill_load(name)`** returns full `SKILL.md` text plus categorized paths for companion files.
3. Gemini reads companion files via `workspace_read` / `workspace_code_pack` (if allowlisted); running scripts via `run_command_task` requires writable mode and authorization.

To enable the two bundled templates—[progressive-code-pack](./examples/skills/progressive-code-pack/SKILL.md) and [senior-code-audit](./examples/skills/senior-code-audit/SKILL.md)—add `"<your-repo-path>\\examples\\skills"` to `sources` in `data\skill_sources.json`. Cloned repositories never auto-register skills.

## Tool Reference

Standard mode publishes **35 tools** over HTTP and Stdio; `remote_slim_tools` publishes **33** (hides `workspace_read_batch` and `workspace_search`); `read_only` publishes only read-only tools.

| Group | Count | Tools | Annotations |
| :--- | ---: | :--- | :--- |
| **Workspace & Roots** | 15 | `workspace_roots`, `workspace_brief`, `workspace_code_pack`, `workspace_set_dir`, `workspace_list`, `workspace_read`, `workspace_read_batch`, `workspace_write`, `workspace_write_batch`, `workspace_patch`, `workspace_patch_preview`, `workspace_patch_commit`, `workspace_patch_batch`, `workspace_search`, `workspace_delete` | Read-only (7) · Non-destructive write (6) · Destructive commit/trash (2) |
| **Read-Only Git** | 1 | `git_read` | Read-only |
| **Local Skills & Spec Handoff** | 4 | `skill_list`, `skill_load`, `spec_handoff`, `spec_status` | Read-only (3) · Non-destructive write (1) |
| **Task Board & Artifacts** | 6 | `task_create`, `task_list`, `task_get`, `task_update_step`, `task_update_status`, `task_archive_artifact` | Read-only (2) · Non-destructive write (4) |
| **Command Runner** | 3 | `run_command_task`, `run_status`, `run_cancel` | Read-only (1) · Destructive (2) |
| **Scheduler & Toast** | 6 | `schedule_create`, `schedule_list`, `schedule_delete`, `schedule_run_now`, `schedule_daemon`, `windows_notify` | Read-only (1) · Non-destructive (3) · Destructive (2) |

<details>
<summary><strong>Code Pack &amp; Two-Phase Patch Quick Reference</strong></summary>

| Workflow | Contract &amp; Bounds |
| :--- | :--- |
| **Scoped search (`workspace_code_pack`)** | Pass `rel_paths` + `query` to search only those files; omit `rel_paths` to scan `project_path`. Literal search (no regex), `case_sensitive=false` by default, `glob` uses `fnmatch` following `case_sensitive`, max **40 matches** (use `workspace_search` for up to **500** when not in slim mode). |
| **Outlines &amp; slicing (`workspace_code_pack`)** | Default `start_line=0, line_count=0` returns metadata/outlines for up to **8 files**. Line slices require **1 file**, `start_line >= 1`, `line_count = 1..200`; paginate at `slice.end_line + 1` and strip `N: ` prefixes before patching. Use `workspace_read` (up to 2,000 lines) for larger slices and `workspace_list` for directories. |
| **Handoff to `workspace_patch`** | Reuse the same `project_path` (supports `.` and `@alias`), mapping `rel_path -> path` and `sha256 -> expected_sha256`. Omitting `project_path` preserves legacy `active_dir` behavior. |
| **Two-phase `preview` / `commit`** | `workspace_patch_preview` validates 1–8 files (exact 4 keys: `path`, `expected_sha256`, `old_text`, `new_text`; `.py`/`.json` syntax always checked; 300s TTL). **Phase 3a commits only 1-file previews.** For multi-file work, commit one file per preview or write a standalone spec via `spec_handoff` (`spec_handoff` does not consume `preview_id`). |
| **Sequential `workspace_patch_batch`** | Up to 12 edits; may partially succeed. Set per-item `check_syntax=false` for intermediate Python/JSON states and re-enable on the final edit. Preserve original encoding/newlines rather than overwriting whole files. |
| **Recovery states** | `receipt_persisted=false`: write already succeeded—retry `workspace_patch_commit` with the same `preview_id` (do not replay the patch). `RECOVERY_REQUIRED`: inspect the reported `rel_path`/hash and reconcile external edits. Hardlinks and Junctions/symlinks are blocked by design. |

</details>

<details>
<summary><strong>Repository structure &amp; key entry points</strong></summary>

- `mcp_server/server.py` / `tool_registry.py` — Shared 35-tool registration, Stdio entrypoint, flat-schema adapter, live `read_only` / `remote_slim_tools` gating, and error redaction
- `mcp_server/remote_server.py` / `remote_auth.py` — Streamable HTTP (`/mcp`), ASGI OAuth/trace middleware, OAuth 2.1 + PKCE + DCR (180s refresh grace window), and `/consent` UI
- `mcp_server/fs_guard.py` / `fs_write_guard.py` / `hardlink_guard.py` / `path_guards.py` — Project-root locking, ancestor reparse/Junction checks, pinned parent handles, hardlink alias blocking, and credential guards
- `mcp_server/code_intel.py` — Five-budget read-only code pack (files, file size, scan bytes, 1.5s wall clock, exact MCP `indent=2` serialized bytes)
- `mcp_server/patch_core.py` / `patch_plan.py` / `patch_schemas.py` / `write_lock.py` / `atomic_writer.py` — Cross-process write lock, BOM/local-newline/encoding-preserving patcher, PEP 263 syntax precheck, and crash-safe Phase 3a preview/commit
- `mcp_server/workspace_fs.py` / `workspace_brief.py` / `windows_recycle.py` — Multi-root sandbox, single-call project snapshot, and two-step Win32 Recycle Bin delete
- `mcp_server/command_runner.py` / `run_worker.py` / `win_job.py` — Minimal-env runner, blocklist, and `CREATE_SUSPENDED` Win32 Job Object binding
- `mcp_server/task_board.py` / `readonly_db.py` / `scheduler.py` / `schedule_daemon.py` / `git_tools.py` / `skills_loader.py` / `spec_handoff.py` — Zero-write SQLite/WAL read snapshots, task ledger, scheduler, read-only Git, trusted skills, and spec handoff
- `scripts/devkit_doctor.py` / `data_permissions.py` / `start-gemini-remote.ps1` / `stop-remote-mcp.ps1` — Read-only environment/schema/ACL doctor and supervisor scripts
- [examples/server-policy.example.json](./examples/server-policy.example.json) & [examples/prompts/gemini-gem-assistant.md](./examples/prompts/gemini-gem-assistant.md) — Server policy template and Gemini Web Gem instructions
- [examples/skills/progressive-code-pack/SKILL.md](./examples/skills/progressive-code-pack/SKILL.md), [examples/skills/senior-code-audit/SKILL.md](./examples/skills/senior-code-audit/SKILL.md), and [examples/skills/spec-run/SKILL.md](./examples/skills/spec-run/SKILL.md) — Bundled skill templates
- [docs/custom-domain-cloudflare-tunnel.md](./docs/custom-domain-cloudflare-tunnel.md), [docs/devkit-integration-plan.md](./docs/devkit-integration-plan.md), [docs/gemini-bridge-upgrade-plan.md](./docs/gemini-bridge-upgrade-plan.md), and [docs/web-to-local-spec-handoff.md](./docs/web-to-local-spec-handoff.md) — Setup and architecture docs

</details>

## Operations & Rollback

### Two `runtime.json` Files & Server Policy

Do not confuse the launcher config with the server policy file:

| File (default installed path) | Purpose &amp; Template |
| :--- | :--- |
| `%USERPROFILE%\.gemini-local-mcp\runtime.json` | **Launcher settings only:** tunnel URL, port, Cloudflare flags, workspace/data paths ([runtime.example.json](./examples/runtime.example.json)). |
| `%USERPROFILE%\.gemini-local-mcp\data\runtime.json` | **Server policy only:** `exec_profile` (`"standard"` \| `"read_only"`) and `remote_slim_tools` (`true` \| `false`) ([server-policy.example.json](./examples/server-policy.example.json)). |

- **Precedence & fail-closed rules:** Server-process env vars (`GEMINI_TASK_EXEC_PROFILE`, `GEMINI_TASK_REMOTE_SLIM_TOOLS`) override `data_dir/runtime.json`. Launcher `runtime.json` is never read as policy (and `devkit_doctor.py` warns if policy keys are misplaced there). Invalid or unreadable policy fails closed to `read_only`.
- **Effective `data_dir`:** When using `-DataDir`, `GEMINI_TASK_DATA_DIR`, launcher `data_dir`, or a repo-local `data/` folder, always edit `<effective_data_dir>\runtime.json` and pass the same `GEMINI_TASK_DATA_DIR` to `devkit_doctor.py`.
- **Restart rules:** Tool declarations are fixed at startup. Switching a `standard` server to `read_only` blocks mutating calls immediately, but **restarting the server and reconnecting clients** is required to refresh `tools/list`—and mandatory to restore standard tools after a `read_only` startup.

### Read-Only Environment & Schema Doctor

Run from the repository root (pass the same `GEMINI_TASK_DATA_DIR` if customized):

```powershell
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py --json
```

Inspects Python 3.11+, `mcp` SDK, `tools/list` schema compliance and byte budgets (35 standard / 33 slim vs 36 KiB ceiling), active `exec_profile`, `data/` isolation and Win32/POSIX ACLs, and misplaced launcher policy keys—without creating files or mutating state. If the venv is missing, run with system Python 3.11+ for diagnostics and restore via `uv sync --project mcp_server`.

### Stop, Emergency Revoke & Passcode Rotation

```powershell
# Stop local MCP and cloudflared cleanly
.\scripts\stop-remote-mcp.ps1

# Emergency stop + revoke all issued OAuth access and refresh tokens immediately
.\scripts\stop-remote-mcp.ps1 -RevokeTokens

# Check OAuth status or rotate Owner Passcode
.\mcp_server\.venv\Scripts\python.exe .\mcp_server\manage_remote.py status
.\mcp_server\.venv\Scripts\python.exe .\mcp_server\manage_remote.py rotate-passcode
```

<details>
<summary><strong>Optional: Windows Desktop shortcut, Stdio setup (Antigravity / Gemini CLI), and full rollback</strong></summary>

### Create a Windows Desktop double-click shortcut

```powershell
$repo = "D:\path\to\gemini-local-mcp"
$desktop = [Environment]::GetFolderPath('Desktop')
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut((Join-Path $desktop "Start Gemini Local MCP.lnk"))
$sc.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$sc.Arguments = "-NoExit -ExecutionPolicy Bypass -File `"$repo\scripts\start-gemini-remote.ps1`""
$sc.WorkingDirectory = $repo
$sc.Save()
```

### Stdio client configuration (Antigravity / Gemini CLI)

Point your client's MCP JSON to `<repo>\mcp_server\.venv\Scripts\python.exe` with `args: ["<repo>\\mcp_server\\server.py"]`, and set `GEMINI_TASK_DATA_DIR` / `GEMINI_TASK_WORKSPACE_ROOT` to `%USERPROFILE%\.gemini-local-mcp\data` and `workspace` so local and remote sessions share one ledger.

### Full rollback

1. Run `.\scripts\stop-remote-mcp.ps1 -RevokeTokens`.
2. Remove the custom app under Gemini **Settings -> Connected Apps**.
3. Delete the Named Tunnel and DNS route in Cloudflare Zero Trust.
4. Delete `%USERPROFILE%\.gemini-local-mcp\` if you want to remove all local OAuth databases, tokens, and logs.

</details>

## License

[MIT](./LICENSE)

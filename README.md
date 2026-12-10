# gemini-local-mcp

English | [简体中文](./README.zh-CN.md)

A local-first Windows MCP server that connects **Gemini App** (Web and Mobile), **Antigravity**, and **Gemini CLI** to allowlisted local project folders. Your source code, command execution, SQLite task board, and OAuth 2.1 keys stay on your Windows machine, exposed remotely only through an outbound tunnel or reverse proxy (such as Cloudflare Tunnel or Tailscale Funnel), or used locally over Stdio.

[Quick Start](#quick-start) · [Architecture](#how-it-works) · [Security Boundaries](#security-boundaries) · [Tools (35)](#tool-reference) · [Local Skills](#local-skills-loader) · [Operations](#operations--rollback)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/en/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/en/hero-light.svg">
    <img src="./assets/readme/en/hero-light.svg" width="100%" alt="gemini-local-mcp overview: local Windows MCP server on 127.0.0.1:18865 with OAuth 2.1, allowlisted roots, SHA-256 patching, Recycle Bin deletion, read-only Git, and SKILL.md package loading">
  </picture>
</p>

## When to Use (and Non-Goals)

- **Use this when:** you run Windows and want Gemini App (Web or Mobile) to inspect code, apply SHA-256 locked patches, query Git, load local `SKILL.md` packs, or run build/test commands inside specific folders without moving code to a VPS or installing browser DOM extensions.
- **Also fits:** teams sharing one local toolset and SQLite task board across **Gemini App** (Streamable HTTP), **Antigravity** (Stdio), and **Gemini CLI** (Stdio).
- **Not a fit for:** macOS/Linux-only workstations (Windows Recycle Bin `SHFileOperationW`, Win32 Job Objects, and Toast notifications are Windows-specific), or users looking for a browser-DOM extension as the core bridge (the MCP server itself needs zero browser extensions; an optional Tampermonkey helper is included separately for reducing click fatigue).

> [!IMPORTANT]
> **Gemini App Mode Requirement:** Custom Connected Apps (MCP) attach in Gemini's **Chat** mode via `@Gemini Task Workspace`. Gemini's cloud-sandbox **Task** mode does not mount personal custom MCP servers on Windows.

## Everyday Workflows

- **Direct execution in Gemini Web (default, no spec needed):** For reading code, Git inspection, code reviews, small multi-file edits, or running tests, message `@Gemini Task Workspace` directly. To use a local skill, mention it by name (for example: `use otto-code-review to review D:\project\app`).
- **Advisory mode + local `/spec-run` (for heavy refactors):** For larger refactors where long 50-call Web Chat turns get slow, start with `@Gemini Task Workspace spec mode: plan <feature> in D:\project\app`. Gemini stays read-only, clarifies edge cases, and calls `spec_handoff` to write `workspace\inbox\LATEST_SPEC.json` and show a Windows Toast; then run `/spec-run` in local Antigravity ([full handoff guide](./docs/web-to-local-spec-handoff.md)).

## Quick Start

**Prerequisites:** Windows 10/11 (verified on Windows 11 + Python 3.14), Python 3.10+, and [`uv`](https://docs.astral.sh/uv/). **No custom domain or Cloudflare account is required to start.** Only Gemini App remote mode needs an HTTPS (port 443) endpoint, which can be a free temporary tunnel, Tailscale Funnel, or your own domain.

### Option A: Install with an AI Coding Agent (Prompt)

Copy and paste this into **Antigravity**, **Claude Code**, **Codex**, **Gemini CLI**, or **Cursor** on Windows:

```text
Follow the README of https://github.com/Isaac-ingrid/gemini-local-mcp to install, test, and configure it on this Windows machine (ask me first which access mode I want—zero-domain Quick Tunnel, Tailscale Funnel / custom HTTPS proxy, Cloudflare Named Tunnel, or local Stdio only—plus my install path and project folders).
Keep all private state outside the repo and never echo raw tokens or passcodes in chat.
```

### Choose Your Access Mode

| Mode | Domain / Account Needed | How It Connects | Best For |
| :--- | :--- | :--- | :--- |
| **Zero-domain quick trial (Gemini App)** | None (only `cloudflared.exe`) | `scripts/run_cf_stack.py` issues a free `https://<random>.trycloudflare.com/mcp` URL | Trying Gemini App in 2 minutes (URL changes on restart) |
| **Zero-domain fixed URL (Gemini App, no Cloudflare)** | Free **Tailscale Funnel** (`*.ts.net`), **ngrok**, or your own Nginx/Caddy/frp | Forward HTTPS 443 -> `http://127.0.0.1:18865`, then run `remote_server.py --public-url https://<your-url>` | Fixed HTTPS URL without buying a domain or using Cloudflare |
| **Permanent custom domain (Gemini App)** | Budget 6–8 digit `.xyz` domain (~\$1/yr) + free Cloudflare Named Tunnel | `scripts/start-gemini-remote.ps1` reading `%USERPROFILE%\.gemini-local-mcp\runtime.json` ([step-by-step guide](./docs/custom-domain-cloudflare-tunnel.md)) | Daily long-term use with a stable URL |
| **Local Stdio (Antigravity / Gemini CLI / Cursor)** | None (no tunnel, no OAuth) | Point your MCP client to `mcp_server/server.py` | Local desktop agents sharing all 35 tools |

### Option B: Manual Setup

#### 1. Install and run local tests first

```powershell
cd mcp_server
uv sync
.\.venv\Scripts\python.exe -m pytest -v
```

**Done when:** all 18 tests pass (`test_server.py` and `test_remote_mcp.py`), confirming local OAuth 2.1 + PKCE + Streamable HTTP (with refresh grace window), `workspace_brief` snapshot, auto-background command handoff, SHA-256 single & batch patching, batch writes, Windows Recycle Bin deletion, secret-file guards & Git output redaction, `spec_handoff` / `spec_status`, and zero `outputSchema`/`anyOf`/`$defs`/`$ref` drift.

#### 2. Separate private state from source code

Keep OAuth databases, passcodes, and tunnel tokens outside your code repositories so allowlisting `D:\project` never exposes credentials:

```powershell
$state = Join-Path $env:USERPROFILE ".gemini-local-mcp"
New-Item -ItemType Directory -Force "$state\data", "$state\workspace", "$state\bin" | Out-Null
Copy-Item .\examples\allowed_roots.example.json "$state\data\allowed_roots.json"
Copy-Item .\examples\skill_sources.example.json "$state\data\skill_sources.json"
```

Edit `%USERPROFILE%\.gemini-local-mcp\data\allowed_roots.json` to list the local project folders you want to expose.

#### 3. Start the server (pick one mode) and pair Gemini App

- **Zero-domain quick trial (no Cloudflare account, no domain):** install `cloudflared` (`winget install --id Cloudflare.cloudflared -e` or drop `cloudflared.exe` into `%USERPROFILE%\.gemini-local-mcp\bin\`) and run:
  ```powershell
  .\mcp_server\.venv\Scripts\python.exe .\scripts\run_cf_stack.py
  ```
- **Permanent custom domain (Cloudflare Named Tunnel, ~\$1/yr numeric `.xyz` domain):** follow the [Custom Domain + Cloudflare Tunnel Guide](./docs/custom-domain-cloudflare-tunnel.md), copy `examples\runtime.example.json` to `%USERPROFILE%\.gemini-local-mcp\runtime.json`, save your Tunnel token in `%USERPROFILE%\.gemini-local-mcp\data\cf_tunnel_token.txt`, and run:
  ```powershell
  .\scripts\start-gemini-remote.ps1
  ```
- **Tailscale Funnel / ngrok / custom HTTPS reverse proxy (no Cloudflare):** forward `https://<your-url>` (port 443) to `http://127.0.0.1:18865`, initialize OAuth once (`manage_remote.py --public-url https://<your-url> init`), and run `.\mcp_server\.venv\Scripts\python.exe .\mcp_server\remote_server.py --host 127.0.0.1 --port 18865 --public-url https://<your-url>`.

1. Open `https://gemini.google.com` -> **Settings** -> **Connected Apps** -> **Add a custom app** and enter the printed `https://<your-url>/mcp`.
2. On the local OAuth consent page, approve with the `owner_passcode` generated in `%USERPROFILE%\.gemini-local-mcp\data\owner_credentials.json`.
3. Switch to **Chat** mode, type `@Gemini Task Workspace`, and ask it to call `workspace_roots`.
4. **(Recommended) Create a dedicated Gemini Gem prompt:** Create a custom Gem in Gemini Web (e.g. `Windows Local Workspace Assistant`) and paste the instructions from [examples/prompts/gemini-gem-assistant.md](./examples/prompts/gemini-gem-assistant.md) (adjusting the directory list to match your `allowed_roots.json`). It enforces `workspace_brief` startup, absolute-path targeting, batched SHA-256 patches, and the `[ALL_DONE]` hard-stop protocol—pairing with `SERVER_INSTRUCTIONS` and Tampermonkey `v0.5.0` to prevent post-task scope creep and cross-project edits.

**Done when:** `http://127.0.0.1:18865/healthz` returns `{"status":"ok","mode":"remote-streamable-http","version":"0.3.0","tool_count":35}`, `https://gemini.google.com/devmode` shows `35 / 35 tools`, and `workspace_brief` returns your allowlisted roots, Git summary, and top-level files.

> [!TIP]
> To cut down repetitive confirmation dialogs, open **Connected Apps -> Gemini Task Workspace Remote -> Permissions** in Gemini and mark trusted read-only tools (`workspace_roots`, `workspace_brief`, `workspace_list`, `workspace_read`, `workspace_read_batch`, `git_read`, `skill_list`, `skill_load`, `spec_status`) as **Always allow**, while keeping `run_command_task` and `workspace_delete` on **Ask every time**. If Gemini Web resets permissions across sessions, see the optional Tampermonkey helper below.

## How It Works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/en/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/en/architecture-light.svg">
    <img src="./assets/readme/en/architecture-light.svg" width="100%" alt="Three-zone trust boundary diagram: Gemini App connects over Cloudflare Named Tunnel to 127.0.0.1:18865, separating allowlisted project roots from the isolated private data directory">
  </picture>
</p>

- **Zero inbound Windows ports:** `remote_server.py` binds strictly to `127.0.0.1:18865` with DNS rebinding protection (`TransportSecuritySettings`); `cloudflared` opens outbound-only HTTP/2 tunnels to Cloudflare Edge.
- **Physical separation of code and state:** `config.py` resolves `%USERPROFILE%\.gemini-local-mcp\data` when no repo-local `data/` folder exists. All path resolvers reject any target inside `data/`, drive roots, or top-level Windows OS directories.
- **Gemini App schema compatibility & lean remote payloads:** All 35 tools set `structured_output=False` (omitting `outputSchema`), avoid `anyOf`/`null`/`$defs`/`$ref` unions, and declare explicit `ToolAnnotations`. Remote Streamable HTTP mode also tightens default read/Git/skill response caps and auto-backgrounds `run_command_task` after 15s to prevent Web Chat `1185` timeouts.

## Mitigating Gemini Web `1185` Errors & Confirmation Fatigue

Heavy Gemini Web Chat sessions run into three platform constraints: per-turn tool-call caps, **Error `1185`** (backend session desync/timeout after heavy tool payloads or long-blocking calls), and a web UI quirk where "Always allow" resets back to "Always ask". This repo addresses them on both the server and browser sides:

1. **Collapse multi-step calls on the server:** `workspace_brief` combines `allowed_roots`, `git status`/`log`, top-level tree, and key docs into **1 read-only call** (replacing 4–5 startup calls); `workspace_write_batch` and `workspace_patch_batch` pack up to 12 file writes or SHA-256 chained edits into **1 call**.
2. **Slim remote payloads (`remote_mode=True`):** Streamable HTTP mode automatically caps `workspace_read` (24 KiB), `workspace_read_batch` (24,000 chars), `git_read` (10,000 chars), and `skill_load` (24,000 chars) so long threads stay light without restricting local Stdio sessions.
3. **15-second auto-background handoff:** In remote mode, any foreground `run_command_task` still running at 15s detaches cleanly into `run_worker.py` and returns `status: "running"` + `run_id` + partial log tail instead of holding the HTTP request open until Gemini Web throws `1185`.
4. **Optional Tampermonkey auto-approve helper ([gemini-mcp-auto-approve.user.js](./examples/userscripts/gemini-mcp-auto-approve.user.js)):**
   - Runs in Tampermonkey's `@sandbox DOM` (bypassing `gemini.google.com` CSP/Trusted Types; enable **Allow User Scripts** on Tampermonkey in `chrome://extensions`).
   - Normalizes Gemini's space-separated tool names (e.g. `workspace write batch` -> `workspace_write_batch`) and auto-clicks `Always allow` / `始终允许` on allowlisted tools (including server-sandboxed `run_command_task`, which remains guarded by `command_runner.py`'s blocklist, minimal env, and Job Object) while **always leaving `workspace_delete`, `workspace_set_dir`, and `schedule_*` manual**.
   - Adds three bottom-right toggle pills: **`Scope` / `锁目录`** (optional per-tab/chat project path prefix lock that blocks write/command cards pointing outside the pinned project with `[⏸ Scope]`), **`MCP Auto: ON/OFF`** (safe tool cards), and an optional per-chat **`Auto Yes` / `Auto 是`** pill (off by default, max 10 follow-up clicks per chat, auto-pauses on chat switch, auto-stops with `[✓ Done]` when `[ALL_DONE]` or completion cues appear, pauses with `[⏸ Action]` on destructive or scope-creep follow-up prompts, and retries once if a swallowed chip is still visible after 4s).
5. **Supervising multiple Gemini sessions in parallel (multi-tab workflow):**
   - Open each concurrent task in its **own browser tab** (`gemini.google.com/app/...`) rather than switching chats inside one tab. The userscript (`v0.5.0`) attaches a `MutationObserver` per tab and updates each tab's browser title with live status badges (`[⏸ Scope]` on out-of-scope path block, `[⏸ Action]` when a manual card or scope-creep prompt waits for you, `[⚠ Stalled]` if stuck connecting for 60s, `[▶ 2/10]` while running, `[✓ Done]` / `[✓ 10/10]` when completed or budget finishes).
   - Add `gemini.google.com` to Chrome/Edge's **Always keep these sites active / Never put to sleep** list so background tabs stay responsive.
   - Because `active_dir` is shared across the local MCP server, assign each parallel tab to a **different project folder**, pass **absolute paths** in your prompts (e.g. `D:\project\app-a` and `D:\project\app-b`), and set the bottom-right **`Scope`** pill per tab to prevent cross-project writes.
6. **Fixing Gemini Web stream stalls ("Connecting to Gemini Task Workspace Remote..." / `ERR_QUIC_PROTOCOL_ERROR`):**
   - **Primary fix (recommended):** Over proxies, Chrome uses HTTP/3 (QUIC / UDP 443) for Google by default; UDP drops trigger `ERR_QUIC_PROTOCOL_ERROR.QUIC_TOO_MANY_RTOS` and kill the session stream (while local MCP stays `200 OK`). Set `chrome://flags/#enable-quic` to **`Disabled`** and relaunch Chrome to force HTTP/2 over TCP.
   - **Recovery if a stream still stalls:** Avoid hitting `F5` immediately (refreshing mid-flight often triggers "Couldn't connect to Gemini"). Instead, click **Stop (■)**, wait 2 seconds, then click **Edit** on your last message to resubmit (or reply `continue`). If the thread is still desynced, open a fresh tab and resume via `task_get` or `spec_status`.
   - **Prevention:** Pin a stable, non-rotating proxy node and keep active parallel tabs to 2–3; `v0.5.0` of the userscript surfaces `[⚠ Stalled]` in the tab title after 60s so you know when to intervene.

## Security Boundaries

| Layer | Concrete Mechanism | Scope / Limit |
| :--- | :--- | :--- |
| **OAuth 2.1 + PKCE** | RFC 9728 + RFC 8414 discovery, `S256` PKCE, RFC 9207 `iss`, RFC 7591 DCR restricted to Google redirect hosts | PBKDF2-HMAC-SHA256 passcode (5-attempt 60s lockout), SHA-256 hashed tokens, refresh rotation, instant `revoke-all` |
| **Allowlisted Roots & Secret Guard** | Local read-only `allowed_roots.json` reloaded per call; `path_guards.py` blocks `.env*`, `.pem`, `.key`, `id_rsa*`, `client_secret*.json` (including NTFS ADS) while allowing `.env.example` | Blocks `../` escape, symlink traversal, drive roots, Windows OS dirs, `data/`, and credential read/write/patch/search/delete |
| **Atomic Patching** | `workspace_read` returns file `sha256`; `workspace_patch` / `workspace_patch_batch` enforce `expected_sha256` + unique match + atomic `os.replace` (chaining same-file hashes in one call) | Prevents overwriting concurrent local IDE edits, partial writes on crash, and unnecessary per-turn tool-call burn |
| **Two-Step Recycle Bin** | `workspace_delete` requires `mode="preview"` (180s one-time token + stat/SHA-256 bind) then `mode="trash"` | Uses Win32 `SHFileOperationW` (`FOF_ALLOWUNDO \| FOF_WANTNUKEWARNING`) with hardlink rollback; refuses dirs, symlinks, `.git` |
| **Read-Only Git** | `git_read` runs allowlisted subcommands directly without a shell and `GIT_TERMINAL_PROMPT=0` | Blocks `-c`, `-C`, `--config`, `--git-dir`, `--upload-pack`, `file://`, and extra args on `branches`/`tags`/`remotes`/`stash_list` |
| **Command Isolation** | Minimal allowlisted env (`SAFE_SUBPROCESS_ENV_KEYS`), PowerShell/CMD blocklist, pure-`ctypes` Win32 Job Object (`KILL_ON_JOB_CLOSE`) | Blocks `iex`, `Invoke-Expression`, `-enc`, `icacls`, `schtasks`, and credential filenames; runs under your Windows user account |

## Local Skills Loader

Agent skills often bundle `references/` guides, `assets/` HTML/SVG templates, and `scripts/` validators, not just a single Markdown file. Register your local skill roots once in `%USERPROFILE%\.gemini-local-mcp\data\skill_sources.json` (see [examples/skill_sources.example.json](./examples/skill_sources.example.json)):

1. **`skill_list(query="")`** scans configured sources live (no restart needed) and returns only `name`, `description`, `skill_dir`, and `resource_dirs` to keep context compact.
2. **`skill_load(name)`** returns the full `SKILL.md` text plus categorized absolute paths for `references`, `assets`, and `scripts`.
3. Gemini reads allowed templates with `workspace_read` / `workspace_read_batch` (if published); scripts via `run_command_task` require writable profile and authorization. Keep `cwd` on the target project.

To load the new trusted templates, merge `"D:\\project\\gemini-local-mcp\\examples\\skills"` into the `sources` array of that owner-managed JSON file, then call `skill_list(query="code")`, `skill_load(name="progressive-code-pack")` or `skill_load(name="senior-code-audit")`. See [progressive exploration](./examples/skills/progressive-code-pack/SKILL.md) and [read-only audit](./examples/skills/senior-code-audit/SKILL.md). Only register directories you trust; cloned repository skills are not automatically loaded. Companion file reads still require an allowlisted path.

## Tool Reference

Standard mode publishes 35 tools over HTTP or Stdio. Remote slim publishes 33 (hides `workspace_read_batch` and `workspace_search`); read_only publishes only permitted read tools. Counts below describe standard mode.

| Group | Count | Tools | Annotations |
| :--- | ---: | :--- | :--- |
| **Workspace & Roots** | 15 | `workspace_roots`, `workspace_brief`, `workspace_set_dir`, `workspace_list`, `workspace_read`, `workspace_read_batch`, `workspace_write`, `workspace_write_batch`, `workspace_patch`, `workspace_patch_batch`, `workspace_search`, `workspace_delete`, `workspace_code_pack`, `workspace_patch_preview`, `workspace_patch_commit` | Read-only (7) · Non-destructive write (6) · Destructive commit/trash (2) |
| **Read-Only Git** | 1 | `git_read` | Read-only |
| **Local Skills & Spec Handoff** | 4 | `skill_list`, `skill_load`, `spec_handoff`, `spec_status` | Read-only (3) · Non-destructive write (1) |
| **Task Board & Artifacts** | 6 | `task_create`, `task_list`, `task_get`, `task_update_step`, `task_update_status`, `task_archive_artifact` | Read-only (2) · Non-destructive write (4) |
| **Command Runner** | 3 | `run_command_task`, `run_status`, `run_cancel` | Read-only (1) · Destructive (2) |
| **Scheduler & Toast** | 6 | `schedule_create`, `schedule_list`, `schedule_delete`, `schedule_run_now`, `schedule_daemon`, `windows_notify` | Read-only (1) · Non-destructive (3) · Destructive (2) |

<details>
<summary><strong>Repository structure & key entry points</strong></summary>

- `mcp_server/server.py` — Shared 35-tool registration and Stdio entrypoint
- `mcp_server/remote_server.py` / `remote_auth.py` — Streamable HTTP (`/mcp`), pure ASGI OAuth/trace middleware, OAuth 2.1 + PKCE + DCR (with 180s refresh grace window), and `/consent` UI
- `mcp_server/workspace_fs.py` / `workspace_brief.py` / `path_guards.py` / `windows_recycle.py` — Multi-root sandbox, single-call project snapshot, credential-file guard, SHA-256 atomic & batch patching, two-step Recycle Bin delete
- `mcp_server/git_tools.py` / `skills_loader.py` / `spec_handoff.py` — Read-only Git inspection, local `SKILL.md` loader, and `workspace/inbox/LATEST_SPEC.json` handoff writer
- `mcp_server/command_runner.py` / `run_worker.py` — Minimal-env execution, blocklist, and Win32 Job Object cleanup
- `mcp_server/task_board.py` / `scheduler.py` / `schedule_daemon.py` — SQLite task ledger, local daemon fallback, Windows Toast notifications
- `scripts/start-gemini-remote.ps1` / `stop-remote-mcp.ps1` / `run_named_cf_stack.py` — Start/stop supervisor reading `runtime.json`
- [examples/prompts/gemini-gem-assistant.md](./examples/prompts/gemini-gem-assistant.md) — Copy-paste Gemini Web Gem instructions template (enforces single-project scope lock, batched SHA-256 patches, and the `[ALL_DONE]` hard-stop protocol)
- [examples/skills/spec-run/SKILL.md](./examples/skills/spec-run/SKILL.md) — Reusable local Antigravity `/spec-run` skill for one-command spec execution
- [examples/userscripts/gemini-mcp-auto-approve.user.js](./examples/userscripts/gemini-mcp-auto-approve.user.js) — Optional Tampermonkey userscript for allowlisted Gemini Web tool confirmations (always keeps `workspace_delete`, `workspace_set_dir`, and `schedule_*` manual, with `[ALL_DONE]` completion brake and per-tab scope lock)
- [docs/custom-domain-cloudflare-tunnel.md](./docs/custom-domain-cloudflare-tunnel.md) — Step-by-step setup for a ~\$1/yr 6–8 digit `.xyz` domain + free Cloudflare Named Tunnel
- [docs/gemini-bridge-upgrade-plan.md](./docs/gemini-bridge-upgrade-plan.md) — Architecture notes and P0/P1 hardening design
- [docs/web-to-local-spec-handoff.md](./docs/web-to-local-spec-handoff.md) — Plan in Gemini App, call `spec_handoff`, then build in local Antigravity via `/spec-run` (Chinese)

</details>

## Operations & Rollback

### Server policy, exploration, and diagnostics

Two different files are named `runtime.json`:

| File (default location) | Purpose |
| :--- | :--- |
| `%USERPROFILE%\.gemini-local-mcp\runtime.json` | Launcher settings: tunnel URL, port, Cloudflare arguments, workspace/data directory selection. Use [runtime.example.json](./examples/runtime.example.json) with `start-gemini-remote.ps1 -RuntimeConfig` if needed. |
| `%USERPROFILE%\.gemini-local-mcp\data\runtime.json` | Server policy only: `exec_profile` and `remote_slim_tools`. With custom `GEMINI_TASK_DATA_DIR` or launcher `data_dir`, place it in that effective data directory. Use [server-policy.example.json](./examples/server-policy.example.json). |

For example, owner-edit the **server policy file** to `{"exec_profile":"read_only","remote_slim_tools":true}` for auditing. Do not put these keys in the launcher file: the server ignores them there, and doctor warns about misplaced keys. No MCP tool may edit server policy. Defaults are `standard` and `false`.

These are the installed-home paths. Local-development setups may fall back to repository `data/`; Stdio prefers home state only when home data exists and repository data does not. The named-tunnel launcher prefers existing home data unless `-DataDir`, `GEMINI_TASK_DATA_DIR` or launcher `data_dir` selects another directory, in that order. Check the launcher's printed Data Dir and pass that same directory to local doctor; always edit the effective **data_dir/runtime.json** policy file.

`GEMINI_TASK_EXEC_PROFILE` overrides the server policy file at startup; `GEMINI_TASK_REMOTE_SLIM_TOOLS` (`1/true/yes/on` or `0/false/no/off`) overrides its slim value. Set variables in the server process's environment, not only the client. Launcher JSON is never a server-policy source. Invalid execution profiles/unreadable policy fail closed to read_only. An already read_only startup remains restricted until restart, even if the file/environment is relaxed. Restart the server and reconnect clients after changing profiles to refresh tool declarations; restoring standard tools after read_only startup requires restart. Switching a standard server to read_only blocks mutating calls immediately, but reconnect/restart is still needed for an accurate published tool list.

- `workspace_code_pack(project_path="D:/project/app", rel_paths=["src/main.py"], query="handler", case_sensitive=false, glob="*.py")` searches only those files; omit `rel_paths` for project search. `glob` uses fnmatch on filename or relative path and follows `case_sensitive` (default false); query is case-insensitive by default and supports literal text, not regex. Search returns at most **40 matches**, while published `workspace_search` supports up to **500**. Remote slim hides search/read_batch, but keeps code_pack, read and list; it trades larger searches and batch body reads for smaller declarations.
- Default `start_line=0, line_count=0` returns metadata/outlines for up to 8 files. Body slices require exactly one `rel_path`, `start_line>=1`, and `line_count=1..200`. Continue at actual `slice.end_line + 1`; follow `truncated`, `truncate_reason`, `next_action`, and per-file outline/import truncation flags. Quota candidate counts refer to scanned files, not necessarily the whole project. Use `workspace_read(max_lines=2000)` for larger slices and `workspace_list` for directories. Strip the displayed `N: ` line prefixes when building exact patch text.
- `project_path="."` uses active_dir; aliases such as `@workspace` select a root without switching active_dir. Pass the **same project_path** to `workspace_patch`, mapping code_pack `rel_path → path` and `sha256 → expected_sha256`. Patch's default `project_path=""` preserves legacy active_dir behavior; explicit project paths require strictly project-relative `path`.
- `workspace_patch_preview` accepts 1–8 files, exactly `path/expected_sha256/old_text/new_text` per edit, and always checks `.py`/`.json` syntax. **Phase 3a commits only single-file previews.** For multiple files, create/commit separate previews (not a cross-file transaction), or hand-write a complete spec for local execution; `spec_handoff` does not consume preview_id. Previews expire after 300 seconds.
- `workspace_patch_batch` is sequential and can partially succeed. Each item can set `check_syntax=false` for intentional intermediate Python/JSON states; re-enable it on the final edit. Preview does not accept `check_syntax` or `start_line`. Preserve original encoding/newlines; do not use whole-file overwrite to bypass a conflict.
- `receipt_persisted=false` means the target was committed: keep the original preview_id and retry the same commit to persist its receipt; do not replay the patch. For `RECOVERY_REQUIRED`, inspect the reported relative path/hash and reconcile external edits with the owner. Expired, uncommitted previews require fresh preview. Hardlinked targets cannot be modified; junction/symlink paths are blocked. Use real paths and owner-managed regular files rather than bypassing guards.

Run the read-only doctor from the repository root, using the same `GEMINI_TASK_DATA_DIR` as your server when customized:

```powershell
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py --json
```

The report includes tool/schema byte budgets, effective profiles, data isolation, ACL status, misplaced policy warnings and repair guidance. `read_only` itself is valid; task/run reads remain available, while writes/commands/schedules and task persistence are unavailable. Doctor never repairs ACLs, initializes state or edits policy. If the venv is absent, run it with Python 3.11+ for dependency diagnostics and restore the locked environment with `uv sync --project mcp_server`.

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
$desktop = [Environment]::GetFolderPath('Desktop')
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut((Join-Path $desktop "Start Gemini Local MCP.lnk"))
$sc.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$sc.Arguments = '-NoExit -ExecutionPolicy Bypass -File "D:\project\gemini-local-mcp\scripts\start-gemini-remote.ps1"'
$sc.WorkingDirectory = "D:\project\gemini-local-mcp"
$sc.Save()
```

### Stdio client configuration (Antigravity / Gemini CLI)

Point your client's MCP JSON to `mcp_server\.venv\Scripts\python.exe` with `args: ["<repo>\\mcp_server\\server.py"]` and set `GEMINI_TASK_DATA_DIR` / `GEMINI_TASK_WORKSPACE_ROOT` to `%USERPROFILE%\.gemini-local-mcp\data` and `workspace` so local and remote sessions share one ledger.

### Full rollback

1. Run `.\scripts\stop-remote-mcp.ps1 -RevokeTokens`.
2. Remove the custom app under Gemini **Settings -> Connected Apps**.
3. Delete the Named Tunnel and DNS route in Cloudflare Zero Trust.
4. Delete `%USERPROFILE%\.gemini-local-mcp\` if you want to remove all local OAuth databases, tokens, and logs.

</details>

## License

[MIT](./LICENSE)

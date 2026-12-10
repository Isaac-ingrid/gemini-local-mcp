# gemini-local-mcp

[English](./README.md) | 简体中文

运行在 Windows 本机的 MCP 工作区服务端，让 **Gemini App（网页端 / 手机端）**、**Antigravity** 和 **Gemini CLI** 按白名单访问本地项目目录。源码、命令执行、SQLite 任务账本和 OAuth 2.1 凭据全部留在本机磁盘；远程接入时仅通过纯出站隧道或 HTTPS 反代（如 Cloudflare Named Tunnel、Tailscale Funnel）转发，本地客户端可直接走 Stdio。

[快速上手](#快速上手) · [工作原理](#工作原理) · [安全边界](#安全边界) · [工具清单（35）](#工具清单) · [本地 Skill 加载](#本地-skill-整包加载) · [运维与回滚](#运维与回滚)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/zh-CN/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/zh-CN/hero-light.svg">
    <img src="./assets/readme/zh-CN/hero-light.svg" width="100%" alt="gemini-local-mcp 概览：仅监听 127.0.0.1:18865 的本机 Windows MCP 服务端，提供 35 个受控工具、OAuth 2.1 鉴权、白名单目录、SHA-256 精准补丁、回收站两步删除、只读 Git 与本地 SKILL.md 加载">
  </picture>
</p>

## 适用场景与非目标

- **适用场景**：你使用 Windows，希望 Gemini 网页端或手机端直接探索本机代码、用 SHA-256 乐观锁修改文件、查 Git、加载可信 `SKILL.md` 模板或跑测试，而无需把代码搬上云端 VPS，也不依赖浏览器 DOM 扩展。
- **三端共用**：一套本机服务与 SQLite 任务板，同时服务 **Gemini App**（Streamable HTTP）、**Antigravity**（Stdio）与 **Gemini CLI**（Stdio）。
- **非目标**：不面向纯 macOS / Linux 环境（回收站 `SHFileOperationW`、Win32 Job Object、ACL 校验与桌面 Toast 为 Windows 专属实现），也不面向多租户公有云沙箱（定位为单机主自托管开发服务）。

> [!IMPORTANT]
> **Gemini App 模式说明**：Windows 端接入自定义 Connected Apps（MCP）需在 Gemini 的 **`Chat` 模式**下通过 `@Gemini Task Workspace` 调用；网页版的 **`Task` 模式**运行在 Google 云端隔离沙箱中，不会挂载个人自定义 MCP。

## 日常两种用法

- **直接在网页端执行（默认）**：用 `workspace_code_pack` 读代码、查 Git、做评审、改几个小文件或跑测试，直接发 `@Gemini Task Workspace` 即可；想调用本地 Skill 时直接点名（例如：`用 senior-code-audit 审一下 D:\project\app`）。
- **参谋模式 + 本地 `/spec-run`（适合跨多文件大改造）**：大型重构连调几十次工具容易触发网页端超时。先发 `@Gemini Task Workspace 参谋模式：规划 D:\project\app 的 <需求>`，让网页端只读分析并调 `spec_handoff` 写入 `workspace\inbox\LATEST_SPEC.json` 与桌面通知，再在本地 Antigravity 发 `/spec-run` 施工（详见[联动指南](./docs/web-to-local-spec-handoff.md)）。

## 快速上手

**前置条件**：Windows 10/11（已在 Windows 11 + Python 3.14 实机验证）、**Python 3.11+** 与 [`uv`](https://docs.astral.sh/uv/)。**没有域名或 Cloudflare 账号也能用。** 只有接入 Gemini App 远程模式才需要 443 端口 HTTPS 入口，免费临时隧道、Tailscale Funnel 或自有域名均可。

### 方式一：直接发提示词让大模型安装（推荐）

在 Windows 上打开 **Antigravity**、**Claude Code**、**Codex**、**Gemini CLI** 或 **Cursor**，复制发送：

```text
请阅读 https://github.com/Isaac-ingrid/gemini-local-mcp 的 README，帮我在这台 Windows 电脑上完成安装、自检和配置（开始前先向我确认接入方式：零域名临时隧道、Tailscale Funnel / 自建反代、Cloudflare Named Tunnel，还是仅本地 Stdio，以及安装目录和需要授权的项目目录）。
请将私密运行态配置放在仓库外，不要在对话中明文输出任何 Token 或口令。
```

### 按条件选择接入方式

| 接入方式 | 是否需要域名 / Cloudflare | 怎么连 | 适用场景 |
| :--- | :--- | :--- | :--- |
| **零域名免费试玩（Gemini App）** | 不需要（仅需 `cloudflared.exe`） | 运行 `scripts/run_cf_stack.py` 自动分配免费 `https://<随机>.trycloudflare.com/mcp` | 2 分钟体验 Gemini App（重启后地址会变） |
| **零域名固定地址（免 Cloudflare）** | 免费 **Tailscale Funnel**（`*.ts.net`）、**ngrok** 或自建反代 | 把 HTTPS 443 转发到 `http://127.0.0.1:18865`，启动 `remote_server.py --public-url https://<你的地址>` | 不买域名也不用 Cloudflare，保留固定地址 |
| **自有域名长期稳定（Gemini App）** | 6–8 位数字 `.xyz` 域名（约 ¥7/年）+ 免费 Cloudflare Named Tunnel | 运行 `scripts/start-gemini-remote.ps1`（[配置指南](./docs/custom-domain-cloudflare-tunnel.zh-CN.md)） | 长期日常使用，地址永久不变 |
| **纯本地 Stdio（Antigravity / Gemini CLI / Cursor）** | 不需要（免隧道、免 OAuth） | 客户端直接指向 `mcp_server/server.py` | 本机桌面 Agent 直接复用全部 35 个工具 |

### 方式二：手动分步安装

#### 1. 安装依赖并运行本地自检

```powershell
cd mcp_server
uv sync
.\.venv\Scripts\python.exe -m pytest -q -k "not recycle and not daemon"
cd ..
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py
```

**完成标志（Done when）**：核心加固、`code_intel`、`patch_plan`、12 格恢复矩阵、只读 DB、ACL 与 doctor 等非破坏性测试全绿（Windows 实测 `87+` 项通过；去掉 `-k` 可包含回收站与守护进程用例），且 `devkit_doctor.py` 输出 `Overall status: PASS`、Schema 零违规（标准 35 / slim 33 工具）。

#### 2. 初始化与源码分离的私密状态目录

把 OAuth 数据库、口令、服务端策略与隧道令牌放在代码仓库之外，避免将项目目录加入白名单时暴露凭据：

```powershell
$state = Join-Path $env:USERPROFILE ".gemini-local-mcp"
New-Item -ItemType Directory -Force "$state\data", "$state\workspace", "$state\bin" | Out-Null
Copy-Item .\examples\allowed_roots.example.json "$state\data\allowed_roots.json"
Copy-Item .\examples\skill_sources.example.json "$state\data\skill_sources.json"
Copy-Item .\examples\server-policy.example.json "$state\data\runtime.json"
```

按需编辑 `%USERPROFILE%\.gemini-local-mcp\data\allowed_roots.json`，登记允许访问的本机项目目录。

#### 3. 选择一种方式启动，并在 Gemini App 完成绑定

- **零域名快速试玩（无需注册 Cloudflare、无需域名）**：安装 `cloudflared`（`winget install --id Cloudflare.cloudflared -e` 或放到 `%USERPROFILE%\.gemini-local-mcp\bin\cloudflared.exe`）后运行：
  ```powershell
  .\mcp_server\.venv\Scripts\python.exe .\scripts\run_cf_stack.py
  ```
- **自有域名长期稳定（Cloudflare Named Tunnel）**：完整步骤见[自有域名 + Cloudflare 指南](./docs/custom-domain-cloudflare-tunnel.zh-CN.md)；配置好 `%USERPROFILE%\.gemini-local-mcp\runtime.json` 与 `data\cf_tunnel_token.txt` 后运行：
  ```powershell
  .\scripts\start-gemini-remote.ps1
  ```
- **Tailscale Funnel / ngrok / 自建 HTTPS 反代**：将 `https://<你的地址>`（443 端口）反代到 `http://127.0.0.1:18865`，先执行 `manage_remote.py --public-url https://<你的地址> init`，再启动 `remote_server.py --host 127.0.0.1 --port 18865 --public-url https://<你的地址>`。

1. 打开 `https://gemini.google.com` → **设置 → Connected Apps → Add a custom app**，填入 `https://<你的地址>/mcp`。
2. 在本机 OAuth 授权页输入 `%USERPROFILE%\.gemini-local-mcp\data\owner_credentials.json` 中的 `owner_passcode`。
3. 切回 **`Chat` 模式**，输入 `@Gemini Task Workspace` 并让它调用 `workspace_roots`。
4. **（可选）配置专属 Gemini Gem**：粘贴 [examples/prompts/gemini-gem-assistant.zh-CN.md](./examples/prompts/gemini-gem-assistant.zh-CN.md) 到新建 Gem 并按需改目录清单。它与 `SERVER_INSTRUCTIONS` 及油猴 `v0.5.0` 联动，固化开局快照、批量补丁与 `[ALL_DONE]` 停机协议。

**完成标志（Done when）**：`http://127.0.0.1:18865/healthz` 返回 `{"status":"ok","mode":"remote-streamable-http","version":"0.3.0","tool_count":35}`，`https://gemini.google.com/devmode` 显示 `35 / 35 tools`（开启 `remote_slim_tools` 时为 `33`），且 `workspace_brief` 返回白名单目录与 Git 摘要。

> [!TIP]
> 想减少日常只读确认弹窗，可在 Gemini **Connected Apps → Gemini Task Workspace Remote → 查看权限** 中把信任的只读工具（`workspace_roots`、`workspace_brief`、`workspace_code_pack`、`workspace_list`、`workspace_read`、`workspace_read_batch`、`git_read`、`skill_list`、`skill_load`、`spec_status`）设为**始终允许**，高风险工具（`run_command_task`、`workspace_patch_commit`、`workspace_delete`）保留**每次询问**。

## 工作原理

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/zh-CN/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/zh-CN/architecture-light.svg">
    <img src="./assets/readme/zh-CN/architecture-light.svg" width="100%" alt="三层信任边界架构图：Gemini App 通过 Cloudflare Named Tunnel 纯出站连接本机 127.0.0.1:18865，将授权项目目录与私密运行状态目录物理隔离">
  </picture>
</p>

- **零开放入站端口**：`remote_server.py` 仅监听 `127.0.0.1:18865` 并开启 DNS 重绑定防护；`cloudflared` 仅发起纯出站 HTTP/2 加密连接。
- **源码与私密状态物理隔离**：`config.py` 默认读取 `%USERPROFILE%\.gemini-local-mcp\data`。所有路径守卫直接拦截 `data/`、盘符根目录、系统目录、祖先重解析点与 NTFS 备用数据流。
- **严格适配 Gemini App 与防 `1185` 瘦身**：全部 35 个工具强制 `structured_output=False`、扁平参数零 `anyOf`/`null`/`$defs`/`$ref` 并声明诚实 `ToolAnnotations`。远程模式自动收紧回包体积，并在命令超过 15 秒时自动转后台。

## 缓解 Gemini 网页端 `1185` 报错与频繁确认

网页端长对话主要面临单轮工具调用上限、**错误 `1185`**（重回包或长阻塞导致云端会话失步/超时）以及「始终允许」跨会话重置。项目从服务端与浏览器端同步处理：

1. **高密度工具压缩轮次**：`workspace_brief` 合并开局 4–5 次查询；`workspace_code_pack` 在 **1 次配额封顶调用**内完成限定范围字面/glob 检索、Python/TS 大纲、行切片与原始 `sha256`；`workspace_write_batch` / `workspace_patch_batch` 将最多 12 次写入或连续补丁合为 1 次调用。
2. **远程模式回包与声明瘦身（`remote_mode=True`）**：自动收紧单次回包上限（`workspace_code_pack` 24 KiB、`workspace_read` 24 KiB、`workspace_read_batch` 24,000 字符、`git_read` 10,000 字符、`skill_load` 24,000 字符）。开启 `remote_slim_tools` 还会隐藏 `workspace_read_batch` 与 `workspace_search`（35 → 33 工具，减少约 1.3 KiB 声明）。
3. **长命令 15 秒自动转后台**：远程模式下同步超过 15 秒的 `run_command_task` 自动移交 `run_worker.py` 在后台继续跑，立即返回 `run_id` 与尾部日志，避免拖死 HTTP 请求。
4. **可选 Tampermonkey 安全白名单脚本（[gemini-mcp-auto-approve.user.js](./examples/userscripts/gemini-mcp-auto-approve.user.js)）**：
   - 以 `@sandbox DOM` 运行（需在 `chrome://extensions` 开启「允许用户脚本」），自动归一化工具名并放行白名单工具；**`workspace_delete`、`workspace_set_dir` 与 `schedule_*` 始终保留人工确认**。
   - 右下角提供三枚开关：**`锁目录` / `Scope`** 按标签页锁定允许写入/跑命令的项目前缀（越界亮 `[⏸ 越界拦截]`）、**`MCP Auto`** 控制安全授权卡、**`Auto 是`** 控制末尾续点（默认关闭、单对话上限 10 次、遇 `[ALL_DONE]` 自动停机、遇发散/删改提示自动暂停）。
5. **多标签页并行托管与断流排查**：
   - 并行任务请分在不同标签页（在 Chrome/Edge 将 `gemini.google.com` 设为永不休眠），分别绑定不同项目目录与 **`锁目录`** 前缀；标签页标题实时显示状态角标（`[▶ 2/10]`、`[⏸ 越界拦截]`、`[⏸ 需确认]`、卡住 60 秒亮 `[⚠ 卡住]`、`[✓ 已完工]`）。
   - 若遇「正在连接...」/ `ERR_QUIC_PROTOCOL_ERROR`，在 `chrome://flags/#enable-quic` 设为 **`Disabled`** 并重启切回 HTTP/2（TCP）；偶发卡住时点 **停止（■）** 等 2 秒再用 **编辑** 重发，不要直接按 `F5`。

## 安全边界

| 防护层 | 具体机制 | 限制与边界 |
| :--- | :--- | :--- |
| **OAuth 2.1 + PKCE** | RFC 9728 / 8414 发现、`S256` PKCE、RFC 9207 `iss`、仅放行 Google 回调的 DCR | PBKDF2-HMAC-SHA256 口令（5 次错误锁 60 秒）、令牌哈希落盘、刷新轮换与一键 `revoke-all` |
| **白名单、重解析点与密钥护栏** | 实时 `allowed_roots.json`；`fs_guard.py`、`hardlink_guard.py`、`path_guards.py` | 拦断 `../` 逃逸、祖先 Junction/符号链接、NTFS ADS、设备名、`data/`、`.env*`/私钥（放行 `.env.example`）以及指向受保护文件的硬链接别名 |
| **原子与两阶段精准补丁** | 跨进程 `write_lock.py`、父目录句柄钉住（`fs_write_guard.py`）、`patch_core.py`、`patch_plan.py` | 保留 BOM、局部 LF/CRLF 与原编码（`ENCODING_CONFLICT`）；执行 PEP 263 `.py`/`.json` 语法预检；替换前及重试前重验身份与 `sha256`；`COMMITTING` 意图支持崩溃幂等恢复 |
| **两步回收站删除** | `workspace_delete` 先 `mode="preview"`（180 秒一次性令牌 + 文件签名绑定）再 `mode="trash"` | Win32 `SHFileOperationW`（`FOF_ALLOWUNDO \| FOF_WANTNUKEWARNING`）加硬链接回滚；拒绝目录、符号链接与 `.git` |
| **只读 Git 查询** | `git_read` 无 Shell 执行白名单子命令，强制 `GIT_TERMINAL_PROMPT=0` 与 `GIT_OPTIONAL_LOCKS=0` | 拦断 `-c`、`-C`、`--config`、`--git-dir`、`--upload-pack`、`file://`，并限制分支/标签/stash 附加参数 |
| **受控命令隔离** | 最小白名单环境变量、高危命令拦截、`win_job.py`（`CREATE_SUSPENDED` → 绑定 Job → `ResumeThread`） | 消除孙进程逃逸窗口，关闭或超时时整棵进程树清理；命令仍以当前 Windows 用户权限运行 |
| **故障关闭 `read_only` 审计档位** | 机主私有 `data/runtime.json`（`exec_profile="read_only"`）、`tool_registry.py`、`readonly_db.py` | 隐藏/拦断写盘、命令、调度与任务写入；在内存中合并已提交 SQLite+WAL 实现零写盘查询；配置异常或非法值自动回退 `read_only` |

## 本地 Skill 整包加载

不少本地 Skill 除了 `SKILL.md` 外还自带 `references/`、`assets/` 与 `scripts/`。在 `%USERPROFILE%\.gemini-local-mcp\data\skill_sources.json` 中登记可信技能根目录（[模板](./examples/skill_sources.example.json)）：

1. **`skill_list(query="")`** 实时扫描已配置目录（无需重启），仅返回精简元数据（`name`、`description`、`skill_dir`、`resource_dirs`）。
2. **`skill_load(name)`** 返回完整 `SKILL.md` 正文与伴随资源的分类路径清单。
3. Gemini 用 `workspace_read` / `workspace_code_pack` 按需读白名单内伴随文件；通过 `run_command_task` 跑脚本需处于可写档位并获授权。

启用仓库自带的两套模板——[progressive-code-pack](./examples/skills/progressive-code-pack/SKILL.md) 与 [senior-code-audit](./examples/skills/senior-code-audit/SKILL.md)——只需把 `"<你的仓库路径>\\examples\\skills"` 加入 `data\skill_sources.json` 的 `sources` 数组。克隆的外部仓库不会自动加载同名 Skill。

## 工具清单

`standard` 档位在 HTTP 与 Stdio 发布 **35 个工具**；`remote_slim_tools` 发布 **33 个**（隐藏 `workspace_read_batch` 与 `workspace_search`）；`read_only` 仅发布只读工具。

| 分组 | 数量 | 工具名 | 安全标注 |
| :--- | ---: | :--- | :--- |
| **工作区与多目录沙箱** | 15 | `workspace_roots`、`workspace_brief`、`workspace_code_pack`、`workspace_set_dir`、`workspace_list`、`workspace_read`、`workspace_read_batch`、`workspace_write`、`workspace_write_batch`、`workspace_patch`、`workspace_patch_preview`、`workspace_patch_commit`、`workspace_patch_batch`、`workspace_search`、`workspace_delete` | 只读（7）· 普通写（6）· 提交 / 回收站删（2） |
| **只读 Git 查询** | 1 | `git_read` | 只读 |
| **本地 Skill 与 Spec 交接** | 4 | `skill_list`、`skill_load`、`spec_handoff`、`spec_status` | 只读（3）· 普通写（1） |
| **任务板与产物归档** | 6 | `task_create`、`task_list`、`task_get`、`task_update_step`、`task_update_status`、`task_archive_artifact` | 只读（2）· 普通写（4） |
| **受控命令执行** | 3 | `run_command_task`、`run_status`、`run_cancel` | 只读（1）· 高风险（2） |
| **定时调度与桌面通知** | 6 | `schedule_create`、`schedule_list`、`schedule_delete`、`schedule_run_now`、`schedule_daemon`、`windows_notify` | 只读（1）· 普通写（3）· 高风险（2） |

<details>
<summary><strong>Code Pack 与两阶段补丁速查</strong></summary>

| 场景 | 契约与边界 |
| :--- | :--- |
| **限定检索（`workspace_code_pack`）** | 同传 `rel_paths` + `query` 仅检索这些文件；省略 `rel_paths` 才遍历 `project_path`。字面量匹配（不支持正则），默认 `case_sensitive=false`，`glob` 用 `fnmatch` 且大小写跟随 `case_sensitive`；上限 **40 条命中**（非 slim 模式下 `workspace_search` 支持最多 **500 条**）。 |
| **大纲与切片（`workspace_code_pack`）** | 默认 `start_line=0, line_count=0` 返回最多 **8 个文件**的元数据/大纲；正文切片要求**恰好 1 个文件**、`start_line >= 1`、`line_count = 1..200`。翻页从 `slice.end_line + 1` 继续，构造补丁前去掉 `N: ` 行号前缀；大段正文用 `workspace_read`（上限 2,000 行），目录树用 `workspace_list`。 |
| **交接到 `workspace_patch`** | 复用同一 `project_path`（支持 `.` 与 `@alias`），把 `rel_path → path`、`sha256 → expected_sha256`。不传 `project_path` 保持既有 `active_dir` 行为。 |
| **两阶段 `preview` / `commit`** | `workspace_patch_preview` 支持 1–8 文件（严格 4 字段：`path`、`expected_sha256`、`old_text`、`new_text`；固定检查 `.py`/`.json` 语法；300 秒有效）。**Phase 3a 仅允许提交单文件预演。** 多文件请逐文件预演提交，或手写完整 spec 走 `spec_handoff`（`spec_handoff` 不消费 `preview_id`）。 |
| **顺序批量 `workspace_patch_batch`** | 最多 12 条补丁，允许部分成功。同文件多步修改可在中间步骤传 `check_syntax=false`，最后一步恢复校验；保留原编码与换行，勿用整文件覆写绕过冲突。 |
| **异常与恢复状态** | `receipt_persisted=false` 表示目标已落盘成功，保留原 `preview_id` 重试同一 commit 补写回执（切勿重放补丁）。`RECOVERY_REQUIRED` 按返回的相对路径/哈希与机主对账外部修改；多硬链接与 Junction/符号链接按安全边界拦截。 |

</details>

<details>
<summary><strong>核心源码入口与设计文档</strong></summary>

- `mcp_server/server.py` / `tool_registry.py` — 35 个工具共享注册、Stdio 入口、扁平 Schema 适配、`read_only` / `remote_slim_tools` 门禁与错误路径脱敏
- `mcp_server/remote_server.py` / `remote_auth.py` — Streamable HTTP（`/mcp`）、ASGI 追踪/鉴权中间件、OAuth 2.1 + PKCE + DCR（180 秒刷新宽限期）与 `/consent` 授权页
- `mcp_server/fs_guard.py` / `fs_write_guard.py` / `hardlink_guard.py` / `path_guards.py` — 项目根锁定、祖先重解析点拦截、父目录句柄钉住、硬链接别名校验与敏感凭据护栏
- `mcp_server/code_intel.py` — 五重配额封顶只读代码包（文件数、单文件上限、总扫描字节、1.5 秒挂钟预算、真实 MCP `indent=2` 响应字节上限）
- `mcp_server/patch_core.py` / `patch_plan.py` / `patch_schemas.py` / `write_lock.py` / `atomic_writer.py` — 跨进程写锁、BOM/局部换行/编码保持补丁器、PEP 263 语法预检与 Phase 3a 崩溃可恢复提交
- `mcp_server/workspace_fs.py` / `workspace_brief.py` / `windows_recycle.py` — 多目录沙箱、一键项目快照与两步 Win32 回收站删除
- `mcp_server/command_runner.py` / `run_worker.py` / `win_job.py` — 最小环境变量执行器、高危拦截与 `CREATE_SUSPENDED` Win32 Job Object 绑定
- `mcp_server/task_board.py` / `readonly_db.py` / `scheduler.py` / `schedule_daemon.py` / `git_tools.py` / `skills_loader.py` / `spec_handoff.py` — 零写盘 SQLite/WAL 只读快照、任务账本、本地调度、只读 Git、可信 Skill 与 Spec 交接
- `scripts/devkit_doctor.py` / `data_permissions.py` / `start-gemini-remote.ps1` / `stop-remote-mcp.ps1` — 只读环境/Schema/ACL 体检与服务启停脚本
- [examples/server-policy.example.json](./examples/server-policy.example.json) 与 [examples/prompts/gemini-gem-assistant.zh-CN.md](./examples/prompts/gemini-gem-assistant.zh-CN.md) — 服务端策略模板与 Gemini Gem 指令模板
- [examples/skills/progressive-code-pack/SKILL.md](./examples/skills/progressive-code-pack/SKILL.md)、[examples/skills/senior-code-audit/SKILL.md](./examples/skills/senior-code-audit/SKILL.md) 与 [examples/skills/spec-run/SKILL.md](./examples/skills/spec-run/SKILL.md) — 内置 Skill 模板
- [docs/custom-domain-cloudflare-tunnel.zh-CN.md](./docs/custom-domain-cloudflare-tunnel.zh-CN.md)、[docs/devkit-integration-plan.md](./docs/devkit-integration-plan.md)、[docs/gemini-bridge-upgrade-plan.md](./docs/gemini-bridge-upgrade-plan.md) 与 [docs/web-to-local-spec-handoff.md](./docs/web-to-local-spec-handoff.md) — 配置与架构设计文档

</details>

## 运维与回滚

### 两份 `runtime.json` 与服务端策略

请勿混淆启动器配置与服务端策略文件：

| 文件（默认安装路径） | 职责与模板 |
| :--- | :--- |
| `%USERPROFILE%\.gemini-local-mcp\runtime.json` | **仅用于启动器配置**：隧道域名、端口、Cloudflare 参数、workspace/data 目录（[runtime.example.json](./examples/runtime.example.json)）。 |
| `%USERPROFILE%\.gemini-local-mcp\data\runtime.json` | **仅用于服务端运行策略**：`exec_profile`（`"standard"` \| `"read_only"`）与 `remote_slim_tools`（`true` \| `false`）（[server-policy.example.json](./examples/server-policy.example.json)）。 |

- **优先级与故障关闭**：服务端进程环境变量（`GEMINI_TASK_EXEC_PROFILE`、`GEMINI_TASK_REMOTE_SLIM_TOOLS`）优先于 `data_dir/runtime.json`。启动器 `runtime.json` 不参与策略解析（误放时 `devkit_doctor.py` 会告警）。非法或不可读策略自动按 `read_only` 拒绝写入。
- **有效 `data_dir`**：使用 `-DataDir`、`GEMINI_TASK_DATA_DIR`、启动器 `data_dir` 或本地仓库 `data/` 时，始终编辑 `<实际 data_dir>\runtime.json`，并向 `devkit_doctor.py` 传入同一 `GEMINI_TASK_DATA_DIR`。
- **重启生效规则**：工具列表在启动时固定。`standard` 运行中切为 `read_only` 会立刻拦断写调用，但刷新 `tools/list` 需**重启服务并重连客户端**；以 `read_only` 启动后恢复 `standard` 工具声明也必须重启。

### 只读环境与 Schema 体检（`devkit_doctor.py`）

在仓库根目录执行（自定义目录时传入同一 `GEMINI_TASK_DATA_DIR`）：

```powershell
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py --json
```

检查 Python 3.11+、`mcp` SDK、`tools/list` 合规性与字节预算（标准 35 / slim 33 对比 36 KiB 上限）、有效档位、`data/` 隔离与 Win32/POSIX ACL，以及启动器策略错放告警，全程只读不改磁盘。若 `.venv` 缺失，可用系统 Python 3.11+ 先诊断，再通过 `uv sync --project mcp_server` 恢复锁定环境。

### 停服、紧急吊销与口令轮换

```powershell
# 优雅停止本机 MCP 与 Cloudflare 隧道
.\scripts\stop-remote-mcp.ps1

# 紧急停服并立即吊销全部已签发的 Access / Refresh Token
.\scripts\stop-remote-mcp.ps1 -RevokeTokens

# 查看授权状态或轮换管理员口令（Owner Passcode）
.\mcp_server\.venv\Scripts\python.exe .\mcp_server\manage_remote.py status
.\mcp_server\.venv\Scripts\python.exe .\mcp_server\manage_remote.py rotate-passcode
```

<details>
<summary><strong>可选：桌面双击快捷方式、Antigravity / Gemini CLI 接入与彻底回滚</strong></summary>

### 创建 Windows 桌面双击启动快捷方式

```powershell
$repo = "D:\path\to\gemini-local-mcp"
$desktop = [Environment]::GetFolderPath('Desktop')
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut((Join-Path $desktop "启动 Gemini Local MCP.lnk"))
$sc.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$sc.Arguments = "-NoExit -ExecutionPolicy Bypass -File `"$repo\scripts\start-gemini-remote.ps1`""
$sc.WorkingDirectory = $repo
$sc.Save()
```

### Antigravity / Gemini CLI（Stdio 模式）接入

在客户端 MCP 配置中将 `command` 指向 `<repo>\mcp_server\.venv\Scripts\python.exe`、`args` 指向 `<repo>\mcp_server\server.py`，并将 `GEMINI_TASK_DATA_DIR` 与 `GEMINI_TASK_WORKSPACE_ROOT` 指向 `%USERPROFILE%\.gemini-local-mcp\data` 和 `workspace`，即可与 Gemini App 共享同一套任务板与白名单。

### 彻底回滚

1. 运行 `.\scripts\stop-remote-mcp.ps1 -RevokeTokens` 停服并吊销全部令牌。
2. 在 Gemini App **设置 → Connected Apps** 中移除自定义应用。
3. 在 Cloudflare Zero Trust 删除 Named Tunnel 及对应 DNS 路由。
4. 如需彻底清除本机凭据与日志，删除 `%USERPROFILE%\.gemini-local-mcp\` 即可。

</details>

## 许可协议

[MIT](./LICENSE)

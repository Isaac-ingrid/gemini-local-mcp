# gemini-local-mcp

[English](./README.md) | 简体中文

运行在 Windows 本机的 MCP 工作区服务端，让 **Gemini App（网页端 / 手机端）**、**Antigravity** 和 **Gemini CLI** 按白名单访问本地项目目录。代码、命令执行、SQLite 任务账本和 OAuth 2.1 凭据全部留在本机磁盘；远程接入时仅通过纯出站隧道或 HTTPS 反代（如 Cloudflare Named Tunnel、Tailscale Funnel）转发，本地客户端也可直接走 Stdio。

[快速上手](#快速上手) · [工作原理](#工作原理) · [安全边界](#安全边界) · [工具清单（35）](#工具清单) · [本地 Skill 加载](#本地-skill-整包加载) · [运维与回滚](#运维与回滚)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/zh-CN/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/zh-CN/hero-light.svg">
    <img src="./assets/readme/zh-CN/hero-light.svg" width="100%" alt="gemini-local-mcp 概览：仅监听 127.0.0.1:18865 的本机 Windows MCP 服务端，提供 OAuth 2.1 鉴权、白名单目录、SHA-256 精准补丁、回收站两步删除、只读 Git 与本地 SKILL.md 加载">
  </picture>
</p>

## 适用场景与非目标

- **适用场景**：你使用 Windows，希望在 Gemini 网页端或手机端直接看本机代码、用 SHA-256 乐观锁改文件、查 Git、加载本地 `SKILL.md` 模板与脚本或跑测试，同时不想把代码搬上云端 VPS，也不想安装依赖网页 DOM 注入的浏览器扩展。
- **三端共用**：一套本机服务与 SQLite 任务板，可同时服务 **Gemini App**（Streamable HTTP）、**Antigravity**（Stdio）与 **Gemini CLI**（Stdio）。
- **非目标**：不面向纯 macOS / Linux 环境（回收站 `SHFileOperationW`、Win32 Job Object 与桌面 Toast 为 Windows 专属实现），也不依赖浏览器扩展作为核心桥接（服务端本身零浏览器扩展依赖；仓库仅另附一份可选的 Tampermonkey 安全白名单脚本用于减少重复点击）。

> [!IMPORTANT]
> **Gemini App 模式说明**：Windows 端接入自定义 Connected Apps（MCP）需在 Gemini 的 **`Chat` 模式**下通过 `@Gemini Task Workspace` 调用；网页版的 **`Task` 模式**运行在 Google 云端隔离沙箱中，不会挂载个人自定义 MCP。

## 日常两种用法

- **直接在网页端执行（默认，无需 spec）**：查代码、看 Git、做评审、改几个小文件、写文档或跑测试，直接发 `@Gemini Task Workspace` 即可；想调用本地 Skill 时顺手点出 Skill 名（例如：`用 otto-code-review 审一下 D:\project\app`），无需固定前缀词。
- **参谋模式 + 本地 `/spec-run`（适合跨多文件大改造）**：跨多文件重构时，单条网页对话连调几十次工具容易变慢或触发云端超时。可以先发 `@Gemini Task Workspace 参谋模式：规划 D:\project\app 的 <需求>`，让网页端只读看代码、澄清边界后调 `spec_handoff`，自动写入 `workspace\inbox\LATEST_SPEC.json` 并弹桌面通知；再切回本地 Antigravity 发 `/spec-run` 施工（详见 [联动指南](./docs/web-to-local-spec-handoff.md)）。

## 快速上手

**前置条件**：Windows 10/11（已在 Windows 11 + Python 3.14 实机验证）、Python 3.10+ 与 [`uv`](https://docs.astral.sh/uv/)。**没有自己的域名或 Cloudflare 账号也能用。** 只有接入 Gemini App 网页/手机端才需要一个 443 端口的 HTTPS 入口，可以用免费免注册临时隧道、Tailscale Funnel 或自有域名。

### 方式一：直接发提示词让大模型安装（推荐）

在 Windows 上打开 **Antigravity**、**Claude Code**、**Codex**、**Gemini CLI** 或 **Cursor**，直接复制发送：

```text
请阅读 https://github.com/Isaac-ingrid/gemini-local-mcp 的 README，帮我在这台 Windows 电脑上完成安装、自检和配置（开始前先向我确认接入方式：零域名临时隧道、Tailscale Funnel / 自建反代、Cloudflare Named Tunnel，还是仅本地 Stdio，以及安装目录和需要授权的项目目录）。
请将私密运行态配置放在仓库外，不要在对话中明文输出任何 Token 或口令。
```

### 按条件选择接入方式

| 接入方式 | 是否需要域名 / Cloudflare | 怎么连 | 适用场景 |
| :--- | :--- | :--- | :--- |
| **零域名免费试玩（Gemini App）** | 不需要（仅需 `cloudflared.exe`） | 运行 `scripts/run_cf_stack.py` 自动分配免费 `https://<随机>.trycloudflare.com/mcp` | 2 分钟体验 Gemini App（重启后地址会变，需重填一次） |
| **零域名固定地址（免 Cloudflare）** | 免费 **Tailscale Funnel**（`*.ts.net`）、**ngrok** 或自建 Nginx/Caddy/frp | 把 HTTPS 443 转发到 `http://127.0.0.1:18865`，启动 `remote_server.py --public-url https://<你的地址>` | 不买域名也不用 Cloudflare，同时保留固定地址 |
| **自有域名长期稳定（Gemini App）** | 6–8 位纯数字 `.xyz` 域名（约 ¥7/年）+ 免费 Cloudflare Named Tunnel | 运行 `scripts/start-gemini-remote.ps1`（详见[域名与 Cloudflare 配置指南](./docs/custom-domain-cloudflare-tunnel.zh-CN.md)） | 长期日常使用，地址永久不变 |
| **纯本地 Stdio（Antigravity / Gemini CLI / Cursor）** | 不需要（免隧道、免 OAuth） | 客户端直接指向 `mcp_server/server.py` | 本机桌面 Agent 直接复用全部 35 个工具 |

### 方式二：手动分步安装

#### 1. 安装依赖并先跑本地自检

```powershell
cd mcp_server
uv sync
.\.venv\Scripts\python.exe -m pytest -v
```

**完成标志（Done when）**：全部 18 项测试通过（`test_server.py` 与 `test_remote_mcp.py`），验证 OAuth 2.1 + PKCE + Streamable HTTP（含令牌刷新宽限期）、`workspace_brief` 一键项目快照、长命令 15 秒自动转后台、SHA-256 单文件与批量补丁、批量原子写入、真实 Windows 回收站、敏感凭据拦截与 Git 输出脱敏、`spec_handoff` / `spec_status` 以及全工具零 `outputSchema` / 零 `anyOf` / 零 `$defs` / 零 `$ref`。

#### 2. 初始化与源码分离的私密状态目录

把 OAuth 数据库、口令与隧道令牌放在代码仓库之外，避免把 `D:\project` 加入白名单时暴露密钥：

```powershell
$state = Join-Path $env:USERPROFILE ".gemini-local-mcp"
New-Item -ItemType Directory -Force "$state\data", "$state\workspace", "$state\bin" | Out-Null
Copy-Item .\examples\allowed_roots.example.json "$state\data\allowed_roots.json"
Copy-Item .\examples\skill_sources.example.json "$state\data\skill_sources.json"
```

按需编辑 `%USERPROFILE%\.gemini-local-mcp\data\allowed_roots.json`，写入你希望授权访问的本机项目目录。

#### 3. 按需选择一种方式启动，并在 Gemini App 完成绑定

- **零域名快速试玩（无需注册 Cloudflare、无需域名）**：安装 `cloudflared`（`winget install --id Cloudflare.cloudflared -e` 或下载放到 `%USERPROFILE%\.gemini-local-mcp\bin\cloudflared.exe`），直接运行：
  ```powershell
  .\mcp_server\.venv\Scripts\python.exe .\scripts\run_cf_stack.py
  ```
- **自有域名长期稳定（Cloudflare Named Tunnel，约 ¥7/年 6–8 位数字域名）**：完整步骤见[自有域名 + Cloudflare Named Tunnel 指南](./docs/custom-domain-cloudflare-tunnel.zh-CN.md)；配置好 `%USERPROFILE%\.gemini-local-mcp\runtime.json` 与 `data\cf_tunnel_token.txt`（兼容 UTF-8 BOM）后运行：
  ```powershell
  .\scripts\start-gemini-remote.ps1
  ```
- **Tailscale Funnel / ngrok / 自建 HTTPS 反代（免 Cloudflare）**：将 `https://<你的地址>`（443 端口）反代到 `http://127.0.0.1:18865`，先执行一次 `manage_remote.py --public-url https://<你的地址> init`，再启动 `.\mcp_server\.venv\Scripts\python.exe .\mcp_server\remote_server.py --host 127.0.0.1 --port 18865 --public-url https://<你的地址>`。

1. 打开 `https://gemini.google.com` → **设置 → Connected Apps（已关联的应用）→ Add a custom app**，填入终端打印出的 `https://<你的地址>/mcp`。
2. 在弹出的本机 OAuth 授权页输入 `%USERPROFILE%\.gemini-local-mcp\data\owner_credentials.json` 中自动生成的 `owner_passcode`。
3. 切回 **`Chat` 模式**，输入 `@Gemini Task Workspace` 并让它调用 `workspace_roots`。
4. **（可选推荐）配置专属 Gemini Gem 提示词**：在 Gemini 网页端新建一个 Gem（如 `windows-本地工作区助手`），将 [examples/prompts/gemini-gem-assistant.zh-CN.md](./examples/prompts/gemini-gem-assistant.zh-CN.md) 中的指令粘贴进去并按需调整目录清单。该提示词固化了 `workspace_brief` 开局、绝对路径优先、SHA-256 批量补丁与 `[ALL_DONE]` 完工即停协议，与服务端 `SERVER_INSTRUCTIONS` 及油猴脚本 `v0.5.0` 联动，可有效防止预设任务做完后继续触发额外修改或串改其他项目。

**完成标志（Done when）**：`http://127.0.0.1:18865/healthz` 返回 `{"status":"ok","mode":"remote-streamable-http","version":"0.3.0","tool_count":35}`，`https://gemini.google.com/devmode` 显示 `35 / 35 tools`，且 `Chat` 中 `workspace_brief` 能一次返回白名单目录、Git 摘要与顶层文件清单。

> [!TIP]
> 想减少日常只读操作的确认弹窗，可在 Gemini **Connected Apps → Gemini Task Workspace Remote → 查看权限** 中把信任的只读工具（`workspace_roots`、`workspace_brief`、`workspace_list`、`workspace_read`、`workspace_read_batch`、`git_read`、`skill_list`、`skill_load`、`spec_status`）设为**始终允许**，高敏工具（`run_command_task`、`workspace_delete`）保留**每次询问**。若遇到网页端权限重置，可参考下方的可选 Tampermonkey 辅助脚本。

## 工作原理

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/zh-CN/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/zh-CN/architecture-light.svg">
    <img src="./assets/readme/zh-CN/architecture-light.svg" width="100%" alt="三层信任边界架构图：Gemini App 通过 Cloudflare Named Tunnel 纯出站连接本机 127.0.0.1:18865，将授权项目目录与私密运行状态目录物理隔离">
  </picture>
</p>

- **零开放入站端口**：`remote_server.py` 仅监听 `127.0.0.1:18865` 并开启 DNS 重绑定防护；`cloudflared` 仅发起纯出站 HTTP/2 加密连接。
- **源码与私密状态物理隔离**：当仓库根目录下不存在 `data/` 时，`config.py` 自动读取 `%USERPROFILE%\.gemini-local-mcp\data`。所有路径解析都会直接拦截 `data/`、盘符根目录和 Windows 系统目录。
- **严格适配 Gemini App 与防 `1185` 瘦身**：全部 35 个工具强制 `structured_output=False`、参数零 `anyOf`/`null`/`$defs`/`$ref` 并声明完整 `ToolAnnotations`。远程 Streamable HTTP 模式自动收紧默认读写/Git/Skill 回包体积，并在 `run_command_task` 同步超过 15 秒时自动转后台返回 `run_id`，避免网页端请求超时触发 `1185`。

## 缓解 Gemini 网页端 `1185` 报错与频繁手动确认

在 Gemini 网页端连续多轮调 MCP 时，最常见的三个痛点是单轮工具调用上限、**错误 `1185`**（长对话回包过重或单次调用阻塞过久导致云端会话失步/超时），以及网页端「始终允许」跨会话重置。项目从服务端与浏览器端同步做了 4 层缓解：

1. **服务端把零碎调用合并成高密度调用**：`workspace_brief` 用 **1 次只读调用**替代开局 4–5 次查询（一次拿到 `allowed_roots`、Git 分支/最近提交、顶层目录树与关键文档预览）；`workspace_write_batch` 与 `workspace_patch_batch` 将最多 12 处写入或同文件 SHA-256 连续补丁压成 **1 次调用**。
2. **远程模式自动回包瘦身（`remote_mode=True`）**：仅对 Streamable HTTP 远程模式收紧单次回包上限（`workspace_read` 24 KiB、`workspace_read_batch` 24,000 字符、`git_read` 10,000 字符、`skill_load` 24,000 字符），放慢长对话膨胀速度，同时不影响本地 Stdio 的完整上限。
3. **长命令 15 秒自动转后台**：远程模式下 `run_command_task` 同步超过 15 秒会自动无缝移交 `run_worker.py` 在后台继续跑，并立刻返回 `status: "running"`、`run_id` 与实时日志尾部，避免单次 HTTP 请求被拖超时触发 `1185`。
4. **可选 Tampermonkey 安全白名单脚本（[gemini-mcp-auto-approve.user.js](./examples/userscripts/gemini-mcp-auto-approve.user.js)）**：
   - 使用 `@sandbox DOM` 运行在扩展隔离沙箱（绕开 `gemini.google.com` 的 CSP / Trusted Types；需在 `chrome://extensions` 中为 Tampermonkey 开启「允许用户脚本」）。
   - 自动将 Gemini 卡片里被换成空格的工具名（如 `workspace write batch`）归一化匹配，对白名单工具（含受服务端高危命令黑名单、最小环境变量与 Job Object 护栏保护的 `run_command_task`）自动点击「始终允许 / Always allow」；**`workspace_delete`、`workspace_set_dir` 与 `schedule_*` 始终保留人工确认**。
   - 右下角提供三枚悬浮开关（中英文界面自适应）：**`锁目录` / `Scope`** 按标签页/对话锁定允许写入或跑命令的项目路径前缀（发现卡片指向其他项目时自动拦截并亮 `[⏸ 越界拦截]`）、**`MCP Auto: ON/OFF`** 控制安全工具授权卡、可选的 **`Auto 是` / `Auto Yes`** 控制自动续点末尾追问气泡（默认关闭，按对话独立计次最多 10 次、切对话自动暂停；检测到 `[ALL_DONE]` / 全部完成信号自动停机亮 `[✓ 已完工]`，命中删除/推送/顺手优化/其他项目等发散追问词自动暂停亮 `[⏸ 需确认]`；点击被吞 4 秒后仍留在页面上会自动补点 1 次）。
5. **同时开多个对话并行托管（多标签页工作流）**：
   - 把每个并行任务开在**独立的浏览器标签页**（`gemini.google.com/app/...`），不要在同一个标签页里来回切对话。油猴脚本 `v0.5.0` 在每个标签页独立运行 `MutationObserver` 并实时更新标签页标题角标（**`[⏸ 越界拦截]`** 表示命中项目路径锁、**`[⏸ 需确认]`** 表示高危工具或发散追问等你手动点、**`[⚠ 卡住]`** 表示「正在连接...」持续超 60 秒、**`[▶ 2/10]`** 表示正在托管、**`[✓ 已完工]`** / **`[✓ 10/10]`** 表示完工停机或额度跑满已暂停），切去干别的事时扫一眼标签栏即可掌握进度。
   - 在 Chrome（`设置 → 性能 → 始终让这些网站保持活动状态`）或 Edge（`永不使这些网站进入睡眠状态`）中添加 `gemini.google.com`，防止后台标签页被浏览器休眠。
   - 由于 `active_dir` 是本机 MCP 全局共享状态，多开时请让不同标签页分别操作**不同的项目目录**，并在提示词中直接写**绝对路径**（如 `D:\project\app-a` 与 `D:\project\app-b`），同时点右下角 **`锁目录`** 绑定当前标签页项目前缀，避免互串工作目录。
6. **排查网页端断流卡死（「正在连接 Gemini Task Workspace Remote...」/ `ERR_QUIC_PROTOCOL_ERROR`）**：
   - **首要根治（强烈推荐）**：代理下 Chrome 默认走 HTTP/3（QUIC / UDP 443）连 Google，UDP 丢包会触发 `ERR_QUIC_PROTOCOL_ERROR.QUIC_TOO_MANY_RTOS` 导致静默断流（本机 MCP 仍 `200 OK`）。打开 `chrome://flags/#enable-quic` 设为 **`Disabled`** 并重启即可切回稳定的 HTTP/2（TCP）。
   - **偶发断流恢复手法**：若仍遇到卡住，不要直接按 `F5` 刷新（容易把当前对话刷成「无法连接到 Gemini」）；先点输入框里的 **停止生成（■）**，等 2 秒后点上一条消息旁的 **编辑（铅笔）图标** 原样重发（或直接发一句 `继续`）。若会话已失步，开新标签页用 `task_get` 或 `spec_status` 接力即可。
   - **预防与提醒**：锁定不自动轮换 IP 的稳定代理节点，同时并发控制在 2–3 个标签页；油猴 `v0.5.0` 会在卡住 60 秒后于标签页标题亮出 **`[⚠ 卡住]`** 提醒你介入。

## 安全边界

| 防护层 | 具体机制 | 限制与边界 |
| :--- | :--- | :--- |
| **OAuth 2.1 + PKCE** | RFC 9728 / 8414 发现、`S256` PKCE、RFC 9207 `iss`、RFC 7591 DCR 仅放行 Google 回调域名 | PBKDF2-HMAC-SHA256 口令（5 次错误锁 60 秒）、令牌哈希落盘、刷新轮换与一键 `revoke-all` |
| **多目录白名单与密钥护栏** | 本地只读 `allowed_roots.json` 实时生效；`path_guards.py` 拦截 `.env*`、`.pem`、`.key`、`id_rsa*`、`client_secret*.json`（含 NTFS ADS），放行 `.env.example` | 拦截 `../` 越界、符号链接逃逸、盘符根目录、系统目录、`data/` 及凭据文件读/写/补丁/搜索/删除 |
| **SHA-256 精准补丁** | `workspace_read` 返回整文件 `sha256`；`workspace_patch` / `workspace_patch_batch` 校验 `expected_sha256` + 唯一匹配 + 原子替换（同文件连续补丁自动接力哈希） | 防止覆盖本机 IDE 并发修改、避免写入中断损坏原文件，并大幅节省单轮工具调用次数 |
| **两步回收站删除** | `workspace_delete` 必须先 `mode="preview"`（180 秒一次性令牌 + 文件签名绑定）再 `mode="trash"` | 纯 `ctypes` 调 Win32 `SHFileOperationW`（`FOF_ALLOWUNDO \| FOF_WANTNUKEWARNING`）加硬链接回滚；拒绝目录、符号链接与 `.git` |
| **只读 Git 查询** | `git_read` 直接以参数列表执行白名单子命令，不经过 Shell 且强制 `GIT_TERMINAL_PROMPT=0` | 拦断 `-c`、`-C`、`--config`、`--git-dir`、`--upload-pack`、`file://`，且 `branches`/`tags`/`remotes`/`stash_list` 禁止附加参数 |
| **受控命令隔离** | 最小白名单环境变量（`SAFE_SUBPROCESS_ENV_KEYS`）、高危命令拦截、Win32 Job Object（`KILL_ON_JOB_CLOSE`） | 拦截 `iex`、`Invoke-Expression`、`-enc`、`icacls`、`schtasks` 与敏感文件名；命令仍以当前 Windows 用户权限运行 |

## 本地 Skill 整包加载

不少本地 Agent Skill 除了单个 Markdown 文件外，还自带 `references/` 规范、`assets/`（HTML/SVG 模板）和 `scripts/` 校验脚本。在 `%USERPROFILE%\.gemini-local-mcp\data\skill_sources.json` 中登记你要启用的技能根目录（模板见 [examples/skill_sources.example.json](./examples/skill_sources.example.json)）：

1. **`skill_list(query="")`** 实时扫描已配置目录（无需重启），只返回 `name`、`description`、`skill_dir` 与 `resource_dirs`，节省上下文。
2. **`skill_load(name)`** 返回完整 `SKILL.md` 正文，并分类给出同目录下 `references`、`assets`、`scripts` 的绝对路径清单。
3. Gemini 用已发布的 `workspace_read` / `workspace_read_batch` 按需读白名单内模板；仅在可写档位且有授权时用 `run_command_task` 在目标项目目录下执行脚本。

启用两套新模板：在上述机主管理 JSON 的 `sources` 数组中合入 `"D:\\project\\gemini-local-mcp\\examples\\skills"`，再调用 `skill_list(query="code")`、`skill_load(name="progressive-code-pack")` 或 `skill_load(name="senior-code-audit")`。模板见[渐进探索](./examples/skills/progressive-code-pack/SKILL.md)与[只读审计](./examples/skills/senior-code-audit/SKILL.md)。只登记可信目录；克隆仓库的 Skill 不会自动加载。伴随文件读取仍须位于白名单目录。

## 工具清单

standard 档位在 HTTP 与 Stdio 发布 35 个工具；远端 slim 发布 33 个（隐藏 `workspace_read_batch` 与 `workspace_search`）；read_only 仅发布允许的只读工具。下表按 standard 档位列出。

| 分组 | 数量 | 工具名 | 安全标注 |
| :--- | ---: | :--- | :--- |
| **工作区与多目录沙箱** | 15 | `workspace_roots`、`workspace_brief`、`workspace_set_dir`、`workspace_list`、`workspace_read`、`workspace_read_batch`、`workspace_write`、`workspace_write_batch`、`workspace_patch`、`workspace_patch_batch`、`workspace_search`、`workspace_delete`、`workspace_code_pack`、`workspace_patch_preview`、`workspace_patch_commit` | 只读（7）· 普通写（6）· 提交／回收站删（2） |
| **只读 Git 查询** | 1 | `git_read` | 只读 |
| **本地 Skill 与 Spec 交接** | 4 | `skill_list`、`skill_load`、`spec_handoff`、`spec_status` | 只读（3）· 普通写（1） |
| **任务板与产物归档** | 6 | `task_create`、`task_list`、`task_get`、`task_update_step`、`task_update_status`、`task_archive_artifact` | 只读（2）· 普通写（4） |
| **受控命令执行** | 3 | `run_command_task`、`run_status`、`run_cancel` | 只读（1）· 高风险（2） |
| **定时调度与桌面通知** | 6 | `schedule_create`、`schedule_list`、`schedule_delete`、`schedule_run_now`、`schedule_daemon`、`windows_notify` | 只读（1）· 普通写（3）· 高风险（2） |

<details>
<summary><strong>核心源码入口与设计文档</strong></summary>

- `mcp_server/server.py` — 35 个工具共享注册与 Stdio 入口
- `mcp_server/remote_server.py` / `remote_auth.py` — Streamable HTTP（`/mcp`）、纯 ASGI 追踪/兼容中间件、OAuth 2.1 + PKCE + DCR（含 180 秒刷新宽限期）与 `/consent` 授权页
- `mcp_server/workspace_fs.py` / `workspace_brief.py` / `path_guards.py` / `windows_recycle.py` — 多目录沙箱、一键项目快照、敏感凭据护栏、SHA-256 单文件与批量补丁、两步回收站删除
- `mcp_server/git_tools.py` / `skills_loader.py` / `spec_handoff.py` — 只读 Git 查询、本地 `SKILL.md` 加载与 `workspace/inbox/LATEST_SPEC.json` 交接落盘
- `mcp_server/command_runner.py` / `run_worker.py` — 最小环境变量执行器、高危拦截与 Win32 Job Object 清理
- `mcp_server/task_board.py` / `scheduler.py` / `schedule_daemon.py` — SQLite 任务账本、非管理员本地调度守护进程与 Windows Toast
- `scripts/start-gemini-remote.ps1` / `stop-remote-mcp.ps1` / `run_named_cf_stack.py` — 自动读取 `runtime.json` 的启停与托管脚本
- [examples/prompts/gemini-gem-assistant.zh-CN.md](./examples/prompts/gemini-gem-assistant.zh-CN.md) — Gemini 网页端专属 Gem 指令模板（内置单项目绝对路径优先、SHA-256 批量补丁与 `[ALL_DONE]` 完工即停协议）
- [examples/skills/spec-run/SKILL.md](./examples/skills/spec-run/SKILL.md) — 本地 Antigravity 一键 `/spec-run` 施工 Skill 模板
- [examples/userscripts/gemini-mcp-auto-approve.user.js](./examples/userscripts/gemini-mcp-auto-approve.user.js) — 可选 Tampermonkey 网页端安全白名单自动确认脚本（`workspace_delete`、`workspace_set_dir` 与 `schedule_*` 始终保留人工确认，内置 `[ALL_DONE]` 完工停机与标签页目录锁）
- [docs/custom-domain-cloudflare-tunnel.zh-CN.md](./docs/custom-domain-cloudflare-tunnel.zh-CN.md) — 约 ¥7/年（\$1/年）6–8 位数字域名注册与 Cloudflare Named Tunnel 完整配置指南
- [docs/gemini-bridge-upgrade-plan.md](./docs/gemini-bridge-upgrade-plan.md) — 架构对比与 P0/P1 安全加固记录
- [docs/web-to-local-spec-handoff.md](./docs/web-to-local-spec-handoff.md) — 网页端 `spec_handoff` 出 Spec、本地 Antigravity `/spec-run` 施工的联动指南

</details>

## 运维与回滚

### 服务端策略、代码探索与自检

两份同名 `runtime.json` 分工不同：

| 默认路径 | 职责 |
| :--- | :--- |
| `%USERPROFILE%\.gemini-local-mcp\runtime.json` | 启动器配置：隧道域名、端口、Cloudflare 参数、workspace/data 目录。模板为 [runtime.example.json](./examples/runtime.example.json)，需要时由 `start-gemini-remote.ps1 -RuntimeConfig` 指定。 |
| `%USERPROFILE%\.gemini-local-mcp\data\runtime.json` | 服务端运行策略：`exec_profile`、`remote_slim_tools`。自定义 `GEMINI_TASK_DATA_DIR` 或启动器 `data_dir` 后，放在实际 data 目录内。模板为 [server-policy.example.json](./examples/server-policy.example.json)。 |

例如由机主编辑**服务端策略文件**为 `{"exec_profile":"read_only","remote_slim_tools":true}`，用于只读审计。不要把这两个字段写进启动器文件：服务端不会从那里加载策略，doctor 会报告错放告警。MCP 工具不能修改策略；默认值为 `standard`、`false`。

上表为已安装到用户目录时的路径；本地开发可能回退到仓库 `data/`。Stdio 仅在用户 data 已存在、仓库 data 不存在时优先使用用户目录。Named Tunnel 启动器优先选已存在的用户 data；显式目录按 `-DataDir`、`GEMINI_TASK_DATA_DIR`、启动器 `data_dir` 的顺序覆盖。查看启动器打印的 Data Dir，并让本地 doctor 使用同一目录；策略始终编辑实际 **data_dir/runtime.json**。

启动时 `GEMINI_TASK_EXEC_PROFILE` 优先于服务端策略文件；`GEMINI_TASK_REMOTE_SLIM_TOOLS`（`1/true/yes/on` 或 `0/false/no/off`）优先于文件中的 slim 配置。变量必须传入服务端进程，只设在客户端无效。启动器 JSON 不参与策略优先级。非法执行档位／不可读策略按 read_only 关闭写入。**以 read_only 启动后，即使放宽文件／环境变量，也必须重启才能恢复 standard 工具声明。** 切换档位后重启服务并重连客户端，以刷新工具清单；standard 运行中改为 read_only 会即时拒绝写调用，但声明刷新仍需要重启／重连。

- `workspace_code_pack(project_path="D:/project/app", rel_paths=["src/main.py"], query="handler", case_sensitive=false, glob="*.py")` 只检索指定文件；省略 `rel_paths` 才遍历项目。`glob` 对文件名或项目内相对路径做 fnmatch，大小写遵循 `case_sensitive`（默认不敏感）；query 默认大小写不敏感，支持字面量、不支持正则。code_pack 上限 **40 条匹配**；已发布的 `workspace_search` 可调至 **500 条**。远端 slim 隐藏 search/read_batch，保留 code_pack/read/list，较小声明的代价是大范围检索和批量正文需拆分调用。
- 默认 `start_line=0, line_count=0` 返回最多 8 文件的元数据／大纲；正文切片要求恰好一个 `rel_path`、`start_line>=1`、`line_count=1..200`。翻页用实际 `slice.end_line + 1`；检查 `truncated`、`truncate_reason`、`next_action` 及逐文件大纲／imports 截断标记。候选计数仅代表已扫描范围，不保证全仓覆盖。大段正文用 `workspace_read(max_lines=2000)`，目录用 `workspace_list`；构造精确补丁时去掉展示用的 `N: ` 行号前缀。
- `project_path="."` 使用 active_dir；`@workspace` 等根 alias 选择项目根，不切换 active_dir。交接到 `workspace_patch` 必须复用**同一 project_path**，并映射 `rel_path → path`、`sha256 → expected_sha256`。patch 默认 `project_path=""` 保持旧 active_dir 行为；显式指定项目根时，path 必须严格相对该项目。
- `workspace_patch_preview` 支持 1–8 文件，逐项严格仅接受 `path/expected_sha256/old_text/new_text`，固定检查 `.py`／`.json` 语法。**Phase 3a 仅单文件预演可 commit。** 多文件须重新逐文件 preview/commit（非跨文件事务），或手写完整 spec 交本地执行；`spec_handoff` 不消费 preview_id。预演有效期 300 秒。
- `workspace_patch_batch` 顺序执行，可能部分成功；单项可设 `check_syntax=false` 跳过 Python/JSON 中间态检查，在最后一步恢复检查。preview 不接受 `check_syntax` 或 `start_line`。保持原编码和换行，不用整文件覆写绕过冲突。
- `receipt_persisted=false` 表示目标已提交成功：保留原 preview_id 重试同一 commit 补写回执，切勿重放补丁。`RECOVERY_REQUIRED` 应按相对路径／哈希核对，与机主对账外部修改；未提交预演过期则重新 preview。多硬链接目标禁止修改，junction／symlink 路径被拦截；应使用真实路径及机主管理的普通文件，不绕过保护。

在仓库根目录运行只读体检；自定义目录时传入与服务端一致的 `GEMINI_TASK_DATA_DIR`：

```powershell
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py
.\mcp_server\.venv\Scripts\python.exe .\scripts\devkit_doctor.py --json
```

报告包含工具与 Schema 字节预算、有效档位、data 隔离、ACL 状态、策略错放告警及修复建议。read_only 本身是正常档位：仍可读任务／运行状态，但不能写入、执行命令、调度或持久化任务。doctor 不修 ACL、不初始化状态、不编辑策略。虚拟环境缺失时，可先用 Python 3.11+ 运行以诊断依赖，再以 `uv sync --project mcp_server` 恢复锁定环境。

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
$desktop = [Environment]::GetFolderPath('Desktop')
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut((Join-Path $desktop "启动 Gemini Local MCP.lnk"))
$sc.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$sc.Arguments = '-NoExit -ExecutionPolicy Bypass -File "D:\project\gemini-local-mcp\scripts\start-gemini-remote.ps1"'
$sc.WorkingDirectory = "D:\project\gemini-local-mcp"
$sc.Save()
```

### Antigravity / Gemini CLI（Stdio 模式）接入

在客户端 MCP 配置中将 `command` 指向 `mcp_server\.venv\Scripts\python.exe`、`args` 指向 `<repo>\mcp_server\server.py`，并将 `GEMINI_TASK_DATA_DIR` 与 `GEMINI_TASK_WORKSPACE_ROOT` 指向 `%USERPROFILE%\.gemini-local-mcp\data` 和 `workspace`，即可与 Gemini App 共享同一套任务板与白名单。

### 彻底回滚

1. 运行 `.\scripts\stop-remote-mcp.ps1 -RevokeTokens` 停服并吊销全部令牌。
2. 在 Gemini App **设置 → Connected Apps** 中移除自定义应用。
3. 在 Cloudflare Zero Trust 删除 Named Tunnel 及对应 DNS 路由。
4. 如需彻底清除本机凭据与日志，删除 `%USERPROFILE%\.gemini-local-mcp\` 即可。

</details>

## 许可协议

[MIT](./LICENSE)

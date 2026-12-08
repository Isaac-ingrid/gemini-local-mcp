# 参考 Gemini-Bridge 的本机 MCP 工作区升级方案

> **参考仓库**：`https://github.com/Sword-New-New/Gemini-Bridge`  
> **目标项目**：`gemini-local-mcp`（本机源码仓与 `%USERPROFILE%\.gemini-local-mcp` 运行态分离）  
> **适用端**：Gemini App（网页/移动端 Streamable HTTP + OAuth 2.1）、Antigravity（Stdio）、Gemini CLI（Stdio）  
> **方案状态**：**已完成并验收通过** — 范围：**P0 + P1**（P2 暂缓）；Git 仅暴露只读 **`git_read`**；Windows 回收站采用 **零依赖 `ctypes` `SHFileOperationW` + 硬链接回滚保护**。

---

## 1. 背景、定位对比与改造原则

### 1.1 架构定位对比

| 维度 | `gemini-task-workspace`（当前） | `Sword-New-New/Gemini-Bridge` |
| :--- | :--- | :--- |
| 传输与鉴权 | 本机 `127.0.0.1:18865` Streamable HTTP + OAuth 2.1（PKCE + DCR + Owner Passcode）+ Cloudflare Named Tunnel | 本机回环 Streamable HTTP + OAuth 2.1/DCR（及桌面端私密网址模式）+ Cloudflare Tunnel |
| 目录与多项目 | 本机只读白名单 `data/allowed_roots.json`（`workspace`、`D:\project`、`D:\agent`）+ 对话内切换 `workspace_set_dir` | 登记项目表 `projects.json` + 工具 `project` 参数 / `file_access_scope` |
| 文件编辑与删除 | 整文件 `workspace_write` + 永久硬删 `workspace_delete` | `apply_patch`（`expected_sha256` 乐观锁 + 原子替换）+ 回收站两步确认删除 |
| Git 与命令执行 | 全部走 `run_command_task`（含 `taskkill /T /F` 与全量继承环境变量） | 独立 `git_read` / `git_exec` + Windows Job Object 进程隔离 + 最小环境变量 + 前缀策略 |
| 任务与本地特色 | **独有**：SQLite 持久化任务板/步骤/产物归档、Windows 定时调度与 Toast 通知、三端共用 | 偏重网页交互：Chrome/Firefox 扩展（Shadow DOM 灵动岛 + Native Messaging）、独立桌面审批托盘 |

### 1.2 核心改造原则

1. **只吸取高 ROI 的后端工程能力，保持零浏览器扩展依赖**：不引入强绑定 `gemini.google.com` 前端 DOM 的扩展，也不绕过官方网页确认流程。
2. **严守本地安全底线**：代码、算力、SQLite、白名单与 OAuth 凭证 100% 留在本机 Windows；`data/` 目录永远不可被远端 MCP 工具读写。
3. **100% 兼容 Gemini App 严格 Schema 校验**：
   - 全部工具保持 `structured_output=False`（禁止生成 `outputSchema`）；
   - 全部工具参数禁止出现 `anyOf` / `null` 联合类型（可选参数一律用 `""`、`0`、`Field(default_factory=list)`）；
   - 全部工具显式声明 `ToolAnnotations(read_only_hint=..., destructive_hint=..., idempotent_hint=..., open_world_hint=...)`，杜绝只读工具被默认标成红色 `Destructive`。
4. **向后兼容现有工具与自动化测试**：不破坏现有 22 个工具的基本调用约定，现有 7 项测试持续保持全绿。

---

## 2. 改造范围总览与分阶段路线

```mermaid
flowchart LR
    P0["P0 核心安全与代码编辑\nworkspace_patch / 回收站删除 / git_read"] --> P1["P1 Windows 执行加固与体验\n最小Env / 命令策略 / 上下文聚合"]
    P1 --> P2["P2 按需进阶\n一次性文件传输票据 / 图片读取"]
```

| 阶段 | 编号 | 升级项 | 主要涉及文件 | 核心收益 |
| :--- | :--- | :--- | :--- | :--- |
| **P0** | P0-1 | 精准补丁编辑 + `sha256` 乐观锁 + 原子写入 + 批量读 | `mcp_server/workspace_fs.py`, `mcp_server/server.py` | 避免整文件覆写丢代码与并发覆盖，降低 Token 和往返次数 |
| **P0** | P0-2 | `workspace_delete` 改走 Windows 回收站 + 两步确认令牌 | `mcp_server/windows_recycle.py`（新）, `mcp_server/workspace_fs.py`, `mcp_server/server.py` | 消除 `D:\project` / `D:\agent` 误删未提交文件的不可逆风险 |
| **P0** | P0-3 | 专用只读 Git 工具 `git_read`（暂不开放 `git_exec`） | `mcp_server/git_tools.py`（新）, `mcp_server/server.py` | 查 `status/diff/log` 免红色 `Destructive` 弹窗，防 Git 参数注入，同时不扩大写/网络暴露面 |
| **P1** | P1-1 | 命令执行加固：最小环境变量 + 扩充高危命令 + Job Object | `mcp_server/command_runner.py`, `mcp_server/run_worker.py` | 不泄漏宿主机敏感环境变量，超时/取消可彻底回收子进程树 |
| **P1** | P1-2 | `workspace_roots` 项目上下文聚合 + 中英双语 `SERVER_INSTRUCTIONS` | `mcp_server/workspace_fs.py`, `mcp_server/server.py` | 首轮调用即获知 Git 分支与顶层说明文件，提升中文自然语言命中率 |
| **P2（暂缓）** | P2-1 | 一次性 Ticket 大文件上传/下载与 `workspace_read_image` | `mcp_server/remote_server.py`, `mcp_server/workspace_fs.py` | 暂不新增公网传输路由，后续有远程互传大文件/截图需求时再启用 |

---

## 3. 详细技术方案

### P0-1：精准补丁编辑 + `sha256` 乐观锁 + 原子落盘

#### 1. 增强 `workspace_read` 返回值
- 在 [workspace_fs.py](../mcp_server/workspace_fs.py) 的 `read_text()` 返回字典中新增 `"sha256"`（整文件原始字节的 SHA-256 十六进制摘要），供后续精准打补丁做乐观锁校验。
- 新增单文件文本读取上限保护（例如 8 MiB）与返回字节上限保护（例如 48 KiB），防止超大日志/压缩 JS 撑爆上下文。

#### 2. 原子写入改造（`write_text` 与 `patch_text` 共用）
- 在目标文件**同目录**创建临时文件（`tempfile.mkstemp(prefix=".mcp-write-", dir=target.parent)`），写完并 `flush` + `os.fsync` 后调用 `os.replace(tmp_path, target)` 原子替换，异常时在 `finally` 中清理临时文件。
- 写入前二次校验目标不是符号链接、不是白名单根目录、不在 `data/` 目录内。

#### 3. 新增工具 `workspace_patch`
- **注解**：`ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)`，`structured_output=False`。
- **参数设计**（严格避免 `anyOf`）：
  ```python
  def workspace_patch(
      path: str,
      expected_sha256: str,
      old_text: str,
      new_text: str,
      start_line: int = 0,
  ) -> dict[str, Any]:
  ```
- **行为约束**：
  1. 校验目标文件当前 SHA-256 必须等于 `expected_sha256`（不匹配则拒绝写入并提示重新 `workspace_read`，防止覆盖本机 IDE 刚做的修改）；
  2. 兼容 LF / CRLF 行尾匹配；`start_line > 0` 时限定匹配起始行；
  3. 仅允许**唯一匹配**：找不到或匹配到 >= 2 处时直接报错（要求模型补充上下文或指定 `start_line`），杜绝误替换；
  4. 原子落盘后返回 `new_sha256`、变更前后行号范围与精简 unified diff（截断在安全长度内）。

#### 4. 新增工具 `workspace_read_batch`（减少多文件往返）
- **注解**：`ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`，`structured_output=False`。
- **参数**：`paths: list[str]`（最多 10 个路径，去重）、`max_lines_per_file: int = 120`。
- 总返回文本受统一字符上限约束，单文件失败不阻断其余文件，返回每份文件的 `sha256`、`content` 或 `error`。

---

### P0-2：安全删除改造（Windows 回收站 + 两步确认令牌）

#### 1. 彻底关闭硬删除，统一进入 Windows 回收站（采用零依赖方案 A）
- 新建 `mcp_server/windows_recycle.py`，把单个普通文件移入 Windows 回收站，**禁止降级回退到 `unlink()` / `rmtree()`**。
- **确定实现（零新增第三方依赖）**：
  1. 在同目录使用 `os.link()` 建立临时硬链接备份（`.mcp-recycle-<uuid>`）；
  2. 通过纯 Python `ctypes` 调用 Win32 `shell32.SHFileOperationW`，设置 `FO_DELETE` 与 `FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING`（若目标卷禁用回收站将导致永久删除，系统直接中止操作而非静默硬删）；
  3. 仅当调用返回 `0`、`fAnyOperationsAborted == False` 且原路径已不存在时才移除硬链接备份；任何异常或中止均自动把硬链接还原回原路径。
  4. **备选降级记录**：若后续在特殊网络卷或策略卷上发现需要 COM `IFileOperationProgressSink` 回执，再切换为安装 `pywin32` + `send2trash`。

#### 2. `workspace_delete` 升级为两步确认协议
- **注解**：`ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)`，`structured_output=False`。
- **参数设计**（无 `anyOf`）：
  ```python
  def workspace_delete(
      path: str,
      mode: str = "preview",          # "preview" 或 "trash"
      confirmation_token: str = "",   # 仅 mode="trash" 时传入
  ) -> dict[str, Any]:
  ```
- **安全护栏**：
  1. **只允许删除单个普通文件**：明确拒绝目录、符号链接/目录联接、白名单根目录、`inbox/tasks/artifacts/schedules` 核心目录以及任何 `.git` 元数据路径；
  2. **大小上限**：单文件不超过 256 MiB；
  3. **两步流程**：
     - `mode="preview"`：计算文件签名 `(st_dev, st_ino, st_size, st_mtime_ns)` 与 `sha256`，在内存/SQLite 生成 180 秒有效的一次性 `confirmation_token`，返回精确绝对路径与确认指引；
     - `mode="trash"`：校验并一次性消费 `confirmation_token`，复核文件签名与 `sha256` 未在预览后变化，随后移入回收站并返回可恢复提示。
  4. **兼容性说明**：此项会刻意收紧原有 `workspace_delete(path, recursive=...)` 的破坏性行为（去掉一键硬删目录能力），同步更新 `test_server.py` 对应测试。

---

### P0-3：专用只读 Git 工具 `git_read`

#### 1. 新建 `mcp_server/git_tools.py`
- 复用 `workspace_fs.resolve_workspace_path` 校验 `repo_path` 必须落在白名单目录内且是存在的目录。
- 所有 Git 子进程统一走列表参数 `["git", "-C", str(repo_dir), ...]`，**绝不经过 Shell 解析**，并强制设置 `GIT_TERMINAL_PROMPT=0`、`CREATE_NO_WINDOW`。

#### 2. 只读工具 `git_read`
- **注解**：`ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`，`structured_output=False`。
- **允许的 `action` 白名单**：
  - `status`、`log`、`diff`、`show`、`rev-parse`、`ls-files`、`grep`、`blame`；
  - 固定无附加参数动作（禁止传入额外 `args` 防 `-D`/`-d` 写入）：`branches`（`branch -a -vv`）、`remotes`（`remote -v`）、`tags`（`tag --list`）、`stash_list`（`stash list`）。
- **参数安全过滤（参考 `Gemini-Bridge`）**：
  - 禁止 `-c`、`--config`、`--config-env`、`--exec-path`、`--git-dir`、`--work-tree`、`--namespace`、`--super-prefix`、`--template`、`--upload-pack`、`--receive-pack`、`--exec`、`--ext-diff`、`--textconv`、`--gui`、`-C`；
  - 禁止 `file://` 及包含 `data/` 受保护路径的参数；
  - 输出默认截断在 16,000 字符（上限 32,000），超时默认 15 秒。

#### 3. 不单独开放 `git_exec` 的边界说明
- `git add` / `commit` / `push` / `reset` 等状态变更与联网操作继续统一收口到受保护的 `run_command_task`（保留破坏性安全确认），不额外暴露专用网络推送工具，保持最小攻击面与工具列表精简。

---

### P1-1：Windows 命令执行加固

针对 [command_runner.py](../mcp_server/command_runner.py) 与 [run_worker.py](../mcp_server/run_worker.py) 做三项加固：

1. **子进程最小白名单环境变量**：
   - 不再 `os.environ.copy()` 透传整机环境变量（防止把本机其他工具的 `OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`TUNNEL_TOKEN` 等泄露给远端命令）；
   - 仅透传必要系统变量：`SYSTEMROOT`, `WINDIR`, `COMSPEC`, `PATHEXT`, `PATH`, `TEMP`, `TMP`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `PROGRAMDATA`, `PROGRAMFILES`, `PROGRAMFILES(X86)`, `PSMODULEPATH`, `HOMEDRIVE`, `HOMEPATH`, `NUMBER_OF_PROCESSORS`，并附加 `PYTHONIOENCODING=utf-8`, `PYTHONUTF8=1`, `GIT_TERMINAL_PROMPT=0`。
2. **扩充 Windows PowerShell / CMD 高危拦截规则**：
   - 在现有 `BLOCKED_PATTERNS` 基础上补充拦截：
     - 动态执行与绕过：`iex`、`Invoke-Expression`、`Invoke-Command`、`EncodedCommand` / `-enc`；
     - 系统权限与凭据变更：`icacls`、`cacls`、`takeown`、`regedit`、`schtasks`、`sc.exe`、`rundll32`、`regsvr32`、`mshta`、`wscript`、`cscript`；
     - 跨目录或敏感目录读取提示：阻止命令文本直接引用本项目的 `data\owner_credentials.json`、`data\cf_tunnel_token.txt`、`data\oauth.db`、`data\allowed_roots.json`。
3. **Windows Job Object 进程树隔离（可选用纯 `ctypes` Kernel32 封装）**：
   - 前台与后台 `run_worker.py` 创建带 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的 Win32 Job Object 并将子进程加入其中；超时、取消或 worker 退出时操作系统内核自动终止整棵进程树，彻底解决孤儿孙进程残留问题（`taskkill /T /F` 保留为兜底）。

---

### P1-2：开局上下文聚合与中英双语指令优化

1. **增强 `workspace_roots` 返回信息**：
   - 保持现有字段不变，为当前 `active_dir` 额外附带轻量 `active_context`：
     - 是否为 Git 仓库、当前分支名、简短脏状态计数（超时 <= 2 秒，失败静默忽略）；
     - 顶层常见说明文件探测（`README.md`、`AGENTS.md`、`GEMINI.md`、`CLAUDE.md`、`pyproject.toml`、`package.json` 是否存在）。
2. **优化 `SERVER_INSTRUCTIONS`（[server.py](../mcp_server/server.py)）**：
   - 增加中英双语触发描述（如“本地代码 / 本机项目 / 本地仓库 / 跑本地测试”）；
   - 明确推荐工作流：`workspace_roots` → `workspace_set_dir` → `git_read` / `workspace_read` → `workspace_patch`（带 `expected_sha256`）→ `run_command_task` 验证；
   - 提示回复中涉及本机路径时用行内反引号清晰标出完整路径。

---

### P2（按需扩展）：一次性票据文件传输与图片读取

仅在后续你确实需要通过 Gemini 网页与本机互传较大二进制文件、日志归档或查看本机截图时再实施：
- 在 [remote_server.py](../mcp_server/remote_server.py) 增加短时一次性随机 Ticket 路由：
  - `GET /download/{ticket}`（`workspace_create_download_url`）：受白名单路径校验，单次/限时（如 120 秒）流式下载；
  - `PUT /upload/{ticket}`（`workspace_create_upload_url`）：限定写入白名单目标路径、原子落盘与大小上限；
- 增加 `workspace_read_image`（限制 <= 5 MiB，校验白名单与 MIME）。

---

## 4. 明确不引入的重型设计及原因

| `Gemini-Bridge` 功能 | 决定 | 原因 |
| :--- | :--- | :--- |
| Chrome / Firefox 浏览器扩展（Shadow DOM 灵动岛 + Native Messaging） | **暂不引入** | 强耦合 `gemini.google.com` 前端 DOM，维护成本高；当前通过 `Chat` 模式 `@Gemini Task Workspace` + Skill 已满足需求 |
| 自动跳过 Gemini 网页确认卡片 | **明确不引入** | 可能触及 Google Connected Apps 平台政策边界；建议改用 Gemini 原生设置（**自定义 → Connected Apps** 中对安全工具设「始终允许」） |
| 独立桌面审批伴侣 GUI 与 256 位私密网址模式 | **暂不引入** | 当前 OAuth 2.1 + PKCE + Owner Passcode 安全性更高且已在网页/移动端稳定运行；若未来要兼容官方 Windows Gemini 桌面客户端且其不支持外部浏览器 OAuth，再作为独立子需求评估 |
| Godot / 无头浏览器插件 | **暂不引入** | 当前项目已可通过本机 Antigravity 接入 `chrome-devtools` 与 `windows-desktop`，无需在远端 MCP 中重复打包浏览器引擎 |

---

## 5. 工具清单变化与兼容性影响

- **新增工具（本次 P0 + P1 落地后总计 22 → 25 个）**：
  - `workspace_patch`（写，非破坏性）
  - `workspace_read_batch`（只读）
  - `git_read`（只读）
- **改造工具（1 个）**：
  - `workspace_delete`：由直接硬删改为两步回收站删除（`mode="preview"|"trash"` + `confirmation_token`）。
- **增强工具（2 个，向后兼容）**：
  - `workspace_read`：返回结果新增 `sha256` 字段；
  - `workspace_roots`：返回结果新增 `active_context`（当前目录 Git 分支/脏状态摘要与顶层说明文件探测）。
- **上线后客户端刷新动作**：
  - 重启本地 MCP + Cloudflare 隧道（`oauth.db` 保留，**无需重新登录授权**）；
  - 在 Gemini App `Developer Mode` 点一次 **`Sync schema`**（或刷新 Connected Apps / 新开 `Chat` 会话）拉取新工具清单（25 个工具）。

---

## 6. 测试验收标准与回滚方案

### 6.1 自动化回归验收清单（`pytest -v`）
1. **补丁与原子写入测试**：
   - `workspace_read` 返回正确 `sha256`；
   - `workspace_patch` 正常替换并返回新 `sha256` + diff；
   - 传入过期/错误 `expected_sha256` 必须报错且不修改原文件；
   - `old_text` 匹配多处时报错拒绝，传入精确 `start_line` 后成功替换；
   - `workspace_read_batch` 跳过越界路径或拒绝越界路径并正常返回合法文件。
2. **回收站两步删除测试**：
   - `mode="preview"` 返回 token 且文件未被删除；
   - 文件在预览后被修改再调用 `mode="trash"` 必须失败；
   - 拒绝删除目录、符号链接、白名单根目录及 `.git` 内文件；
   - 正常两步删除后调用回收站后端并确认原路径已移除（单元测试中注入 mock 回收站 + 补 1 条真实 Windows 临时文件回收站烟雾测试）。
3. **只读 Git 工具测试**：
   - 在 `tmp_path` 初始化临时 Git 仓库，验证 `git_read(status/log/diff/branches)` 成功返回；
   - 验证 `-c`、`--git-dir`、`--upload-pack`、`file://` 及 `branches` 附带额外参数均被拒绝；
   - 验证越界仓库路径被 `PermissionError` 拦截。
4. **命令执行加固测试**：
   - 宿主机注入测试用敏感环境变量（如 `FAKE_SECRET_TOKEN=xyz`），验证 `run_command_task` 子进程读取不到该变量；
   - 验证 `iex`、`Invoke-Expression`、`schtasks`、`icacls` 以及引用 `data/oauth.db` 的命令被拒绝；
   - 验证后台超时/取消后子进程树被彻底清理。
5. **远程 MCP Schema 兼容性测试（`test_remote_mcp.py`）**：
   - 断言全部工具**零 `outputSchema`**、**零 `anyOf`**；
   - 断言 `workspace_read_batch`、`git_read` 具备 `readOnlyHint=True, destructiveHint=False`；
   - 断言 `workspace_patch` 具备 `destructiveHint=False`。

### 6.2 回滚方案
- 所有改动均局限在 `mcp_server/` 与 `docs/`，不修改系统全局配置、Cloudflare 隧道配置或 `data/oauth.db`；
- 实施前可先用本地 Git 提交（或备份 `mcp_server/` 快照），若任何新工具在 Gemini App 端出现异常，还原代码并重启 `scripts/start-gemini-remote.ps1` 即可秒级回退。

---

## 7. 已确认决策记录

| 决策项 | 选定方案 | 核心理由 |
| :--- | :--- | :--- |
| **实施范围** | **P0 + P1 一次性落地**，P2（大文件票据路由/图片读取）暂缓 | P0 + P1 均为纯后端小改动，一次重启与 `Sync schema` 即可生效；暂不新增公网上传/下载端点 |
| **Git 工具边界** | **仅暴露只读 `git_read`**，不单独开放 `git_exec` | 覆盖 80%+ 日常只读查仓场景并消除红色确认卡；写/推送操作收口至受保护的 `run_command_task`，避免扩大暴露面 |
| **Windows 回收站实现** | **选项 A：零依赖 `ctypes` `SHFileOperationW` + 硬链接回滚保护** | 不引入重量级 `pywin32` 依赖，避免 Python 3.14 兼容与编译风险；通过 `FOF_WANTNUKEWARNING` + 硬链接备份守住绝不静默硬删底线 |

> 后续确认开工时，严格按本文档第 3、5、6 节实现、跑通全部 `pytest` 回归测试并平滑重启隧道服务。

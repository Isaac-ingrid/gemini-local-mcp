# `gemini-local-mcp` 融合 `gemini-desktop-devkit` 架构升级方案（修订版 v0.2）

> **参考项目**：`D:\agent\gemini-desktop-devkit`（`v1.2.0`）  
> **目标项目**：`D:\project\gemini-local-mcp`（Windows 本机工作区 MCP Server，源码仓与运行态目录分离）  
> **适用客户端**：Gemini App（网页端 / 移动端 Chat 模式 Streamable HTTP + OAuth 2.1）、Antigravity（Stdio）、Gemini CLI（Stdio）  
> **当前版本**：`v0.2`（基于对抗式架构评审与存量源码核验收敛，待确认后按阶段实施）

---

## 0. 版本修订摘要（`v0.1` → `v0.2`）

结合架构对抗评审意见与对 `mcp_server/` 存量代码的逐行核查，`v0.2` 做出以下关键收敛：

1. **优先修复 3 处已核实的存量底座缺陷**：在叠加新工具前，先行修复 `workspace_fs.py::patch_text` 的整文件 CRLF 改写与 `cp936` 静默转 UTF-8、`command_runner.py` / `run_worker.py` 子进程启动后才绑定 Win32 Job Object 的竞态窗口，以及路径校验仅查末端重解析点而未逐级校验父目录与 NTFS 备用数据流（ADS）的问题。
2. **执行 30% YAGNI 减法裁剪**：
   - **砍掉高误伤写入模式**：放弃手写 TS 括号状态机改代码、首尾双锚点跨块替换、自动插 `import` 及隐式同文件哈希续链；写入端仅保留**基于原始字节快照的唯一精确文本替换**。
   - **砍掉独立 `workspace_audit_pack` 与前端死文件强门禁**：纯标准库无法可靠解析 `@/` 路径别名、动态路由与 Barrel 导出；改为在只读代码包中附带区分“事实 / 线索 / `unknown`”的轻量诊断，少注册独立工具以节省网页端 `tools/list` 声明预算。
   - **砍掉仓库级 `SKILL.md` 自动合并与配置扩权**：`skills_loader.py` 仅加载机主 `data/skill_sources.json` 配置的可信全局技能，防止不可信仓库同名技能劫持或注入指令；仓库 `.gemini-devkit.json` 仅允许收窄 `ignore_dirs`。
   - **撤除原地多文件 `atomic=True` 事务承诺**：NTFS 逐文件 `os.replace` 不是跨文件原子事务；改为“**单文件一步直达（保留 `workspace_patch` 便捷性）+ 多文件两阶段预演与可补偿提交（`preview` / `commit`）**”。
   - **将 Swarm 移出首发主线，设为 Phase 4 评估门**：先用只读代码包 + 精确补丁解决主要往返瓶颈；若后续实测仍需 Swarm，自第 1 秒起即作为带 `request_id` 幂等的异步任务运行，且**仅产出待审补丁提案（`proposal_ready`），不自动落盘，不启用 CLI 隐式回退**。
3. **适配单机主自托管场景的运行档位折中**：不强制要求普通用户手工创建低权 Windows 服务账户或一刀切永久关闭远端测试能力，而是在机主私有 `data/runtime.json` 中引入 `"exec_profile": "standard" | "read_only"` 服务端硬开关（审阅不可信外部仓库时一键切为只读档位，从注册表层关闭命令执行、定时任务与写盘入口）。

---

## 1. 背景痛点、威胁模型与工程约束

### 1.1 核心痛点
在 Gemini 网页端（Chat 模式，`@Gemini Task Workspace`）操作本机大型仓库时，主要效率损耗来自**云端—本机串行探索往返**（查目录、看函数签名、搜引用、切片读取往往消耗 6～12 轮调用，推高响应耗时并增加触发网页端 `(1185)` 异常或约 60 秒 SSE 连接假死的概率）。

### 1.2 威胁模型与信任边界
- **主体定位**：单机主自托管本机开发服务（机主通过本机回环 + Cloudflare Tunnel / Tailscale + OAuth 2.1 Owner Passcode 自用），非多租户公有云沙箱。
- **核心防御面**：**间接提示词注入（Indirect Prompt Injection）与本地误伤防呆**——当网页端同时浏览外部网页或检视克隆下来的第三方开源仓库（含其中不可信的 `README.md`、`AGENTS.md`、`.gemini-devkit.json`、源码注释）时，仓库内的任何文本都属于**不可信资料**，不得因此扩大读取范围、覆盖受保护配置、静默损坏非 UTF-8 文件或未经确认外发源码。

### 1.3 五条硬性工程约束
1. **零新增第三方 PyPI 依赖**：`mcp_server/pyproject.toml` 保持仅依赖 `mcp`（Python 3.11+ 标准库 + `ctypes` Win32 API）。
2. **Gemini 网页端 Schema 零违规与字节预算**：全部工具保持 `structured_output=False`（禁止 `outputSchema`）；参数签名与生成后的 JSON Schema **不得包含 `anyOf`、`null` 可空联合或未受控的 `$defs/$ref` 嵌套引用**，复杂数组参数统一采用单层内联固定字段对象 Schema，并在 `pytest` 中对 `tools/list` 序列化总字节数做快照门禁。
3. **`data/` 与敏感凭据硬隔离**：`data/` 目录、`path_guards.py` 定义的 `.env`/私钥文件对远端工具不可读写；错误信息仅返回相对路径与稳定错误码，不回显宿主机敏感绝对路径或凭据片段。
4. **分级诚实 `ToolAnnotations`**：仅无副作用的纯读取工具可标 `read_only_hint=True`；所有写盘、提交、命令与异步任务工具如实标注 `read_only_hint=False`（高危项标 `destructive_hint=True`），不靠伪造只读注解绕过宿主确认框。
5. **模块职责清晰**：按“文件系统访问守卫”“只读代码智能包”“补丁预演与可补偿提交”拆分独立模块，避免向已超千行的 `workspace_fs.py` 与 `server.py` 继续堆砌横切逻辑。

---

## 2. 存量底座缺陷核验与先行修复清单（Phase 1 必做）

在合入任何 `devkit` 新能力前，先修复存量源码中已确认的 3 处底层问题：

| 编号 | 存量位置 | 已核实缺陷描述 | `v0.2` 修复方案 |
| :--- | :--- | :--- | :--- |
| **B-1** | `mcp_server/workspace_fs.py`<br>(L605, L631, L636–639) | 1. `uses_crlf = "\r\n" in text` 只要文件中存在一处 CRLF，就会把整文件换行统一改写为 CRLF，污染未修改行；<br>2. `cp936` 编码遇到无法编码字符时捕获 `UnicodeEncodeError` 静默回退为 `utf-8` 写盘。 | 改为基于保留行尾符（`keepends=True`）的**局部区间字节合成**：未触及的前后缀保持原始字节与 BOM；替换块沿用被替换区间的局部换行符（若被替换区间内部混合 LF/CRLF 且边界歧义则拒绝并报错）；原编码无法编码新文本时显式报错 `ENCODING_CONFLICT`，拒绝静默转码。 |
| **B-2** | `mcp_server/command_runner.py` (L475–483)<br>`mcp_server/run_worker.py` (L45–53) | 先调用 `subprocess.Popen` 启动进程，再调 `job.assign_pid(proc.pid)` 且未检查返回值；子进程在绑定前若快速派生孙进程可能逃逸出 Job Object。 | 在 Windows 下通过 `CREATE_SUSPENDED`（`0x00000004`）挂起创建子进程（配置禁止脱离的 Job 标志），校验 `AssignProcessToJobObject` 返回成功后再 `ResumeThread`；任一步失败立即 `TerminateProcess` 并关闭句柄。 |
| **B-3** | `mcp_server/workspace_fs.py`<br>(L88–146, L578) | `resolve_workspace_path` 返回 `Path` 后由调用方重新按路径打开；仅末端检查重解析点，未逐级检查祖先目录 Junction/Symlink，未显式拦截 NTFS ADS（`file.py:stream`）与设备路径，且 `base_root` 仅锁到白名单大根（如 `D:\project`）而非当前目标项目根。 | 新建 `mcp_server/fs_guard.py` 统一文件访问入口：拒绝盘符外的 `:`（ADS）、`\\.\` / `\\?\` 设备前缀与保留设备名（`CON`/`NUL`/`PRN`/`AUX`/`COM*`/`LPT*`）；限定在显式指定的 `project_root` 内逐级校验祖先目录无 `FILE_ATTRIBUTE_REPARSE_POINT`；读取/哈希与写入前均通过 `os.fstat` / Win32 文件句柄校验卷 ID 与文件索引（VolumeSerialNumber + FileIndex），远程写首版拒绝硬链接数 `st_nlink > 1` 的目标。 |

---

## 3. `devkit` 组件取舍与收敛矩阵（`v0.2`）

下表汇总对 `D:\agent\gemini-desktop-devkit`（`v1.2.0`）各组件的处置决策（实际往返减少幅度与耗时表现视目标仓库体量及磁盘性能而定）：

| `devkit` 原始模块 | `v0.2` 处置决策 | `gemini-local-mcp` 落点 | 取舍依据 |
| :--- | :--- | :--- | :--- |
| `dev_turbo.py`<br>(大纲 / 切片 / 字面检索) | **精简重构合入** | `mcp_server/code_intel.py`（新）<br>工具：`workspace_code_pack` | 最高 ROI 特性：单次只读调用返回受控搜索命中、Python AST 大纲、TS 顶层声明线索、精确行段切片及同一文件句柄算出的原始字节 `sha256`。 |
| `audit_engine.py`<br>(3 跳审计雷达 / 死文件扫描) | **砍掉独立工具，降级为轻量线索** | 内聚至 `code_intel.py` 的可选诊断字段 | 避免纯标准库在路径别名与动态导入下误报“死文件”或“断链”；只输出有明确行号证据的事实与低耦合候选线索，不作强制门禁。 |
| `patch_engine.py`<br>(锚点 / Python & TS AST 写盘) | **砍掉锚点与 AST 写盘，升级精确补丁与两步预演** | `mcp_server/patch_plan.py`（新）+ `workspace_fs.py` | 消除手写 TS 状态机与双锚点选错代码块导致静默破坏代码的风险；保留单文件 `workspace_patch`，新增多文件 `workspace_patch_preview` / `workspace_patch_commit`。 |
| `.gemini-devkit.json`<br>(自定义 Hook / 验证车道) | **仅保留只读 `ignore_dirs` 收窄** | `mcp_server/code_intel.py` | 严禁读取仓库配置自动触发 `shell=True` Hook 或扩张 `doc_roots`/`skill_roots`。 |
| `skills/*/SKILL.md`<br>(7 大全局技能) | **砍掉仓库级自动扫描，仅精选可信全局模板** | `examples/skills/`（机主按需配入 `data/skill_sources.json`） | 杜绝外部仓库同名 `SKILL.md` 覆盖全局技能；精选整理适配新工具契约的只读审计与渐进式检索指南。 |
| `swarm_ctl.py` + `dev_swarm_dispatch` | **延后至 Phase 4 评估门（且改为只产提案）** | Phase 4 按需新建 `mcp_server/swarm_runner.py` | 先验证 Phase 2–3 是否已解决网页端 80%+ 痛点；若启用，必须走 `run_id` + `request_id` 异步提案流，不直改工作区。 |
| `installer/*` (`cua-driver` 等) | **砍掉 GUI 自动化，仅留只读体检脚本** | `scripts/devkit_doctor.py`（新） | 去除 macOS 专有逻辑，仅做本地环境、Schema 合规性与 `runtime.json` 档位只读自检。 |

---

## 4. 核心模块详细技术方案（`v0.2`）

### 4.1 模块一：统一文件守卫与运行档位开关（`mcp_server/fs_guard.py` + `config.py`）

1. **`exec_profile` 服务端运行档位**：
   - 在 `data/runtime.json`（及环境变量 `GEMINI_TASK_EXEC_PROFILE`）支持 `"standard"`（默认，兼容存量开发工作流）与 `"read_only"`（安全审阅档位）。
   - 当 `exec_profile == "read_only"` 时，`register_workspace_capabilities` 在服务端**直接不注册且拒绝调用**所有写盘、删除、命令执行（`run_command_task`）与定时调度（`schedule_*`）工具，仅暴露只读浏览、代码包与 Git 只读查询。
2. **受控路径与文件身份绑定（`fs_guard.py`）**：
   - 统一校验入口：将传入的 `project_path` 解析并锁定到某一已授权白名单根下的具体项目根目录，子路径必须为该项目根下的规范相对路径（禁止 `..` 逃逸到同一白名单根下的兄弟项目、禁止盘符外 `:` ADS、禁止设备名）。
   - 祖先链无重解析点校验：从白名单根到目标文件逐级读取 `os.lstat(cur).st_file_attributes`，任一层含 `FILE_ATTRIBUTE_REPARSE_POINT` 即拒绝。
   - 同一句柄快照：打开文件后通过 `os.fstat(fd)` 提取 `(st_dev, st_ino, st_size, st_nlink)`，用该句柄直接读取原始字节计算 `sha256`，消除路径检查与读取之间的替换窗口。

### 4.2 模块二：五重配额封顶的只读代码包（`mcp_server/code_intel.py` → `workspace_code_pack`）

- **工具注解**：`ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`，`structured_output=False`。
- **扁平无 `anyOf` 参数签名**：
  ```python
  def workspace_code_pack(
      project_path: str = ".",
      rel_paths: list[str] = Field(default_factory=list),
      query: str = "",
      start_line: int = 0,
      line_count: int = 0,
      include_outline: bool = True,
      case_sensitive: bool = False,
      glob: str = "",
  ) -> dict[str, Any]:
  ```
- **五重资源硬封顶（防止大仓扫描卡死或转义后撑爆网页上下文）**：
  1. **最大遍历文件数**：单次最多检查 `400` 个候选源码文件（自动跳过 `.git`、`node_modules`、`.venv`、`dist`、`build` 及 `path_guards.py` 受保护文件；目标仓 `.gemini-devkit.json` 仅可追加额外忽略目录名）；
  2. **单文件大小上限**：跳过 `> 1 MiB` 的超大文本/产物文件及含 `\x00` 的二进制文件；
  3. **累计扫描字节上限**：单次调用累计读取磁盘不超过 `8 MiB`；
  4. **挂钟时间上限（Wall-Clock Budget）**：纯 Python 扫描超过 `1.5s` 立即停止后续遍历，返回已收集结果并标记 `"truncated": True, "truncate_reason": "time_budget_exceeded"`；
  5. **实际序列化响应字节上限**：对最终 JSON `dumps` 后的 UTF-8 字节数封顶（`remote_mode=True` 下 `<= 24 KiB`，Stdio 下 `<= 40 KiB`），不再仅按未转义字符数粗略截断。
- **能力边界（区分事实与线索，不冒充编译器）**：
  - **精确原始快照**：对 `rel_paths` 指定的文件（最多 8 个），返回文件总行数、编码名称、换行类型（`LF` / `CRLF` / `MIXED`）、**整文件原始字节 `sha256`**；当指定单个文件且 `start_line > 0, line_count > 0`（上限 200 行）时，返回带行号的精确切片。
  - **大纲与引用线索**：Python 文件用 `ast.parse` 提取顶层/类成员定义起止行号（`Lstart-Lend`）与显式 `import` 事实；TS/JS 文件提取顶层 `export` / `function` / `class` / `interface` / `type` 起始行号与字面相对路径线索（无法静态确认的别名或动态导入一律标 `"resolution": "unknown"`，不武断标为断链或死文件）。
  - **字面量检索（`query`）**：默认大小写不敏感，`case_sensitive=True` 启用大小写敏感；同时传 `rel_paths` 时仅检索指定文件，否则遍历项目。`glob` 按文件名或项目内相对路径做 fnmatch，大小写遵循 `case_sensitive`（默认不敏感） 过滤。最多 `40` 条命中；截断后按 `next_action` 缩小范围，非正则。候选列表超过 120 项、大纲超过 50 项、imports 超过 40 项均有截断标识。
  - **不可信资料标记**：返回结构显式包含 `"trust_level": "untrusted_repo_content"`，提醒模型切勿将源码注释或仓库文档当作系统指令执行。
- **网页端工具声明瘦身**：服务端 `data_dir/runtime.json` 的 `remote_slim_tools=true` 在远端隐藏 `workspace_read_batch` 与 `workspace_search`（35 → 33 工具，Stdio 保留 35）。code_pack 检索上限 40，旧 search 可调至 500；批量正文仍需单文件切片或 workspace_read，不宣称完全等价。配置路径、环境优先级与重启规则见双语 README。

### 4.3 模块三：单基线精确补丁与两阶段可补偿提交（`mcp_server/patch_plan.py` + `workspace_fs.py`）

- **保留单文件快捷入口**：`workspace_patch(project_path="", ...)` 默认保持按 active_dir 解析；非空 project_path 将 path 锁为项目内相对路径，与 code_pack 复用同一项目根、rel_path → path、sha256 → expected_sha256。默认检查 Python/JSON；batch 可对中间步骤设 check_syntax=false、最后一步恢复检查。
- **多文件两阶段入口（`workspace_patch_preview` + `workspace_patch_commit`）**：
  - **Schema 防呆设计**：不暴露自由字典 `list[dict[str, Any]]`，也不依赖可能生成 `$defs/$ref` 的深层嵌套模型；在工具注册层校验或内联单层固定字段对象数组 Schema，每项仅含 4 个必填字符串字段：`path`（项目内相对路径）、`expected_sha256`（64 位十六进制）、`old_text`、`new_text`。
  - **阶段 1：`workspace_patch_preview(project_path, edits)`**（`read_only_hint=False, destructive_hint=False`）：
    1. 限制每批 `1..8` 个文件；通过 `(st_dev, st_ino)` 校验**同一实际物理文件在单批次内最多出现 1 次**（拒绝隐式哈希续链与硬链接别名重复修改；远程模式拒绝 `st_nlink > 1` 的目标文件）；
    2. 在内存中完成全部目标的 `expected_sha256` 比对、唯一精确匹配、局部换行/编码序列化，并对生成后的 `.py` 字节执行无执行的 `compile(source_bytes, rel_path, "exec")` 编译检查（`.json` 执行 `json.loads` 检查）；
    3. 任一文件失败即返回精确错误码（`SHA256_MISMATCH` / `AMBIGUOUS_MATCH` / `TARGET_NOT_FOUND` / `MIXED_NEWLINE_CONFLICT` / `ENCODING_CONFLICT` / `SYNTAX_ERROR`），零文件写入；
    4. 全部通过后，将绑定了 `(project_root, target_file_ids, base_sha256_map, candidate_bytes_map, unified_diffs, expires_at)` 的预演计划暂存至受保护的状态目录（有效期 300 秒），返回 `preview_id` 与各文件精简 diff 供用户/模型目视确认。
  - **阶段 2：`workspace_patch_commit(preview_id)`**（`read_only_hint=False, destructive_hint=True`）：
    - **当前 Phase 3a**：允许多文件 `preview`、仅单文件 `commit`。多文件须重新逐文件 preview/commit（非跨文件事务），或手写完整 spec 经 `spec_handoff` 交本地执行；spec_handoff 不消费 preview_id。`receipt_persisted=false` 表示内容已提交，保留原 preview_id 重试同一 commit 补写回执；`RECOVERY_REQUIRED` 须按安全相对路径及原因对账，不能重放原补丁。
    - **以下仅为未来 Phase 3b 设计，当前未实现**：完成完整故障注入测试后再考虑多文件**可补偿提交（Compensating Commit）**：
      1. 跨进程互斥锁协调写入，先在受保护恢复日志（`patch_journal`）落盘原文件完整备份字节、目标文件 ID、前后 `sha256` 与批次状态；
      2. 逐个准备同目录临时文件并重验目标当前身份与 `base_sha256` 未被外部 IDE 修改；遇到瞬态占用（`WinError 5 / 32`）做最多 3 次短退避重试（`50ms / 150ms / 300ms`）；
      3. 若第 $k$ 个文件替换失败，按 $k-1 \dots 1$ 倒序回滚——**仅当已替换文件的当前文件 ID 与字节哈希仍等于本次刚写入的 `new_sha256` 时才恢复原备份**；若回滚期间已被外部进程再次修改，则停止覆盖、保留原备份并标记 `RECOVERY_REQUIRED`，冻结相关路径直至人工确认；
      4. 明确返回四态结果之一：`COMMITTED`、`ABORTED_NO_WRITE`、`ROLLED_BACK`、`RECOVERY_REQUIRED`；重复提交同一已 `COMMITTED` 的 `preview_id` 幂等返回原回执。

### 4.4 模块四：可信全局 Skill 模板与只读环境体检（`examples/skills/` + `scripts/devkit_doctor.py`）

1. **可信全局 Skill 边界**：
   - 保持 `skills_loader.py` **仅从 `data/skill_sources.json` 读取机主显式授权的目录**，不添加 `repo_path` 动态合并外部仓库技能。
   - 在 `examples/skills/` 下整理 2 套贴合 `v0.2` 工具契约的精简全局技能模板（供机主自愿拷入全局技能目录）：
     - `progressive-code-pack`：指导模型用 1 次 `workspace_code_pack` + `Slice +1 Layer`（连带查看状态机兄弟分支与直接调用点）替代多轮零散 `workspace_list` / `workspace_read`；
     - `senior-code-audit`：吸收 `ponytail-audit` 的只读审查框架（先核对证据行再报 Bug / 并发与负载隐患 / 缺失关键单测 / 冗余代码删减建议），不依赖高误报的静态死文件器。
2. **只读体检脚本 `scripts/devkit_doctor.py`**：
   - 本地命令行一键检查：Python 版本、`mcp` SDK 版本、`tools/list` JSON Schema 合规性（零 `outputSchema` / `anyOf` / `$ref` 及总字节数统计）、`data/` 目录权限与 `runtime.json` 当前 `exec_profile` 状态。

### 4.5 模块五（Phase 4 评估门，默认延后）：只产提案的异步单后端 Swarm

> **准入前提**：仅在 Phase 1～3 上线并通过真实任务对比测试（统计网页端平均往返轮次、P95 耗时、`(1185)` 发生率）后，若 7+ 文件跨模块任务仍有显著瓶颈才启动本阶段。

- **从第 1 秒起即为持久化异步任务**：不做“前 12 秒同步、超时变后台”的双态切换。`swarm_dispatch(project_path, goal, files, request_id)` 入口校验 `request_id` 幂等性（同键同参返回既有 `run_id`，同键异参拒绝），立即登记任务并返回 `{"run_id": "sw_...", "kind": "swarm", "status": "queued", "revision": 1, "retry_after_ms": 3000}`。
- **统一复用 `run_status` / `run_cancel` 契约**：在内部运行注册表按 `kind` 路由（`"command"` 走进程树终止，`"swarm"` 走持久化 `cancel_requested` 标志并在状态事务中丢弃迟到响应，不把 Swarm ID 传给 `taskkill`）。
- **单供应商、预算硬封顶与源码外发显式授权**：仅读取机主私有 `data/swarm_config.json` 中配置的单一固定 HTTPS 供应商与明确允许外发的项目白名单（不读仓库 `.env`，不跟随 HTTP 重定向发送凭据，不启用 `gemini` CLI 回退）；派发前锁定最大请求数、并发数、输入/输出 Token 与总时长预算。
- **只产提案、聚合验证后再人工确认合入**：状态流转为 `queued → running → validating → proposal_ready`（异常终态：`failed` / `timed_out` / `cancelled`）。服务端在私有临时快照区聚合所有分片候选补丁并运行编译/类型预检（无验证环境则标 `unverified`），**绝不后台直写用户工作区**；最终由机主审阅提案摘要后通过独立提交动作落盘。

---

## 5. 分阶段落地与量化验收路线

| 阶段 | 范围与交付物 | 准出与 `pytest` 验收标准 |
| :--- | :--- | :--- |
| **Phase 1**<br>封边界与底座修复 | 1. `mcp_server/fs_guard.py`（祖先重解析点、ADS/设备名拦截、项目根锁、句柄级身份）；<br>2. 修复 `workspace_fs.py` 局部换行/字节保持与 `ENCODING_CONFLICT`；<br>3. 修复 `command_runner.py` / `run_worker.py` `CREATE_SUSPENDED` 入 Job；<br>4. `config.py` / `server.py` 支持 `exec_profile="read_only"`。 | • 存量单测全绿；<br>• 新增混合 LF/CRLF、`cp936` 非法字符、目录 Junction 穿越、ADS 路径拒绝、挂起进程入 Job 失败即终止测试；<br>• 新增 `tools/list` 快照测试：断言零 `outputSchema` / `anyOf` / `$ref`，记录声明总字节基线。 |
| **Phase 2**<br>上线只读代码包 | 1. `mcp_server/code_intel.py` 与 `workspace_code_pack`；<br>2. `scripts/devkit_doctor.py` 与 `examples/skills/` 两套只读/检索模板；<br>3. 评估 `remote_mode` 工具声明精简。 | • 覆盖五重配额封顶（文件数、单文件大小、累计字节、1.5s 超时截断、24KiB 序列化上限）单测；<br>• 验证同一句柄返回的 `sha256` 与 `workspace_patch` 完全一致；<br>• Gemini 网页端真实挂载与多文件探索往返次数对比实测。 |
| **Phase 3**<br>两阶段精确补丁 | 1. `mcp_server/patch_plan.py`（`workspace_patch_preview` + 单文件 `workspace_patch_commit` 首发）；<br>2. 恢复日志与故障注入验证完备后，按需开启多文件可补偿提交。 | • 覆盖内联 Schema Gemini 兼容性、重复物理文件拦截、硬链接拦截、Python `compile()` 语法错零落盘测试；<br>• 若启用多文件补偿提交，必须通过模拟第 $k$ 文件 `PermissionError` 回滚及外部并发修改进入 `RECOVERY_REQUIRED` 的故障注入测试。 |
| **Phase 4**<br>异步提案 Swarm（按需） | 仅在 Phase 2–3 实测数据证明确有必要时实施 `swarm_runner.py`。 | • 通过 `request_id` 幂等重试、取消与结果发布竞态、重启恢复、预算超限熔断及未授权外发拦截测试。 |

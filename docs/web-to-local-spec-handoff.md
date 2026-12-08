# 网页端出 Spec，本地 Antigravity 一键施工

> Plan in Gemini App (Web), build in local Antigravity. Gemini App reads real code via MCP, clarifies requirements, and calls `spec_handoff` to write one spec file + `LATEST_SPEC.json` pointer + Windows Toast. Antigravity runs `/spec-run` to execute it.

## 为什么这样分工

| 角色 | 负责 | 不负责 |
| :--- | :--- | :--- |
| **Gemini 网页端**（Chat 模式，`@Gemini Task Workspace`） | 只读勘察真实代码、反问澄清需求、调用 `spec_handoff` 落盘 | 连续读写几十个代码文件 |
| **本地 Antigravity**（`/spec-run`） | 自动读 `LATEST_SPEC.json`、核对 `Base Commit`、按白名单实现、跑测试与提交 | 重新讨论需求 |

- 网页端用的是 Gemini App 自己的额度和长上下文，不占本地 Agent 的额度。
- 网页端全程只做只读勘察 + 1 次 `spec_handoff`，避免高频大载荷写文件触发 `(1185)`。
- `spec_handoff` 固定写入 `%USERPROFILE%\.gemini-local-mcp\workspace\inbox\`，**完全不受 `active_dir` 切换影响**，并自动探测目标仓库的 `base_commit` / `base_branch`、更新 `LATEST_SPEC.json`、弹出桌面 Toast 提醒。

```text
Gemini 网页端 (参谋模式)               共享工作区 inbox/                       本地 Antigravity
只读勘察 → 5 问澄清 → spec_handoff ──▶ spec-<date>-<slug>.md + LATEST_SPEC.json ──▶ /spec-run
                                       + Windows Toast 提醒                        核对 HEAD → 施工 → 验收
```

## 一次性准备

1. **权限闸门**：在 Gemini **设置 → Connected Apps → Gemini Task Workspace → 查看权限**里，只读工具可设为**始终允许**；写/执行工具（`workspace_write`、`workspace_patch`、`workspace_delete`、`run_command_task`、`spec_handoff`）保持**每次询问**。
2. **安装本地 `/spec-run` Skill**：将本仓库的 [examples/skills/spec-run/SKILL.md](../examples/skills/spec-run/SKILL.md) 复制到 `%USERPROFILE%\.gemini\config\skills\spec-run\SKILL.md`（全局生效，任意项目都能用 `/spec-run`）。

## 日常 3 步自动化流程

### 1. 网页端一句话开场（不用贴长模板）

`SERVER_INSTRUCTIONS` 已内置 `参谋模式` 约定。在 Gemini 网页端新开 `Chat` 对话，发一句即可：

```text
@Gemini Task Workspace 参谋模式：规划 D:\project\<你的项目> 的 <一句话需求>
```

网页端会自动保持只读，分片读真代码（单次不超过 200 行），并从「业务逻辑」「交互/接口细节」「边界异常」三个维度向你提最多 5 个澄清问题。

### 2. 聊透后一句话收口（自动写盘 + 桌面弹窗）

```text
需求已对齐，调用 spec_handoff 输出 300-1000 字精简 Spec（含 Goal、Allowed Files、Contracts & Edge Cases、Atomic Steps、Verification）。
```

点「允许」通过 `spec_handoff` 确认卡片后，服务端会自动：
- 写入 `%USERPROFILE%\.gemini-local-mcp\workspace\inbox\spec-<YYYYMMDD>-<slug>.md`；
- 探测目标仓库当前 Git `base_commit` 和 `base_branch`，更新 `inbox\LATEST_SPEC.json`（`status: "ready"`）；
- 弹出一条 Windows 桌面 Toast 提醒。

### 3. 切回 Antigravity 一键施工

不用记文件名，也不用粘贴长提示词，在 Antigravity 里直接发：

```text
/spec-run
```

Antigravity 会自动读取 `LATEST_SPEC.json`：
1. 核对目标仓库当前 `HEAD` 是否与 `base_commit` 一致（若期间代码变动会先停下确认）；
2. 严守 `Allowed Files` 名单（确需改名单外文件会先停下询问）；
3. 按 `Atomic Steps` 实现并跑完 `Verification` 中的全部命令；
4. 验证通过后把 `LATEST_SPEC.json` 更新为 `"status": "done"`，不擅自 `commit / push`，等你决定是否接 `/otto-code-review` 或 `/otto-git`。

## 进阶：可选后台定时巡检（`/automation`）

如果你希望连切换窗口打 `/spec-run` 都省掉，可以用 Antigravity 原生的 `/automation` 配一个定时巡检任务（如每 5 分钟检查 `%USERPROFILE%\.gemini-local-mcp\workspace\inbox\LATEST_SPEC.json`）：发现 `status == "ready"` 就自动按 `spec-run` 流程施工并在完成后发桌面通知，否则直接结束。建议先手工跑顺 `/spec-run` 几轮再决定是否开启无人值守巡检。

## 安全与使用边界

- **Spec 是计划，不是盲目命令**：本地 `/spec-run` 保留 `Base Commit` 核对、越界先问、不自动提交推送三道闸。
- **单需求单对话**：网页端每完成一个需求的 `spec_handoff`，下一个需求新开一条 Chat，进一步降低 `(1185)` 概率。

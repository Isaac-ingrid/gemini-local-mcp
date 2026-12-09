# 自有域名 + Cloudflare Named Tunnel 长期固定地址配置指南

[English](./custom-domain-cloudflare-tunnel.md) | 简体中文

如果你想给 **Gemini App（网页端 / 手机端）** 配一个永久不变的 `https://mcp.<你的域名>/mcp` 地址，又不想买云端 VPS、也不想在 Windows 防火墙开放入站端口，最省钱稳定的组合是：**低价纯数字域名 + 免费 Cloudflare Named Tunnel**。

> **分工原则**：第 1–3 步只需要你在网页里点几下（买域名 + Cloudflare 建隧道）；**第 4 步起的所有本机安装、写配置、建桌面快捷方式与联调自检，直接交给本地 AI 编程助手自动完成即可**。
> - **域名成本**：6–9 位纯数字 `.xyz` 域名（如 `123456.xyz`、`12345678.xyz`）在常见域名商（Spaceship、Porkbun、Namecheap、Dynadot 等）通常约 **\$1 美元 / 年（约 ¥7 人民币 / 年）**；具体首年与续费价格以结账页为准。
> - **Cloudflare 费用**：免费版 **\$0/月**，自动签发 HTTPS 证书；Windows 开放 **0 个入站端口**。

---

## 第 1 步：注册一个 6–9 位纯数字域名（人工）

1. 打开支持自定义 NS 服务器的域名注册商（如 Spaceship、Porkbun、Namecheap、Dynadot 等）。
2. 搜索一个未注册的 **6–8 位（或 9 位）纯数字 `.xyz` 域名**（通常约 ¥7 / 年或 \$1 / 年）。
3. 正常结算注册即可，**无需**购买主机、邮箱或付费 SSL 证书。

---

## 第 2 步：把域名托管到 Cloudflare（人工）

1. 登录 [Cloudflare 控制台](https://dash.cloudflare.com/)。
2. 在左侧菜单依次点击 **Domains → Overview → Add an existing domain**，输入你的域名（例如 `123456.xyz`），点击 **Continue**。
3. 选择底部的 **Free（免费计划）**，记录 Cloudflare 分配给你的两条名称服务器（NS 记录）。
4. 回到你的域名注册商后台，把该域名的 DNS / Nameservers 切为自定义并填入这两条 Cloudflare NS 记录，等待几分钟状态变为 **Active** 即可。

---

## 第 3 步：在 Cloudflare 创建 Tunnel 并绑定路由（人工）

1. 在 Cloudflare 控制台菜单直接进入 **Tunnels**（新版面板已有独立入口，无需翻找旧版 Zero Trust 深层菜单）。
2. 点击 **Create a tunnel** → 选择 **Cloudflared** → 起名（如 `gemini-local-mcp`）→ 保存后，在连接器命令里找到 `--token eyJ...` 后面的长字符串，**先复制到本地记事本或直接存进 `%USERPROFILE%\.gemini-local-mcp\data\cf_tunnel_token.txt`**（不要在聊天中明文发送）。
3. 进入该隧道详情页，按新版界面配置公网入口：
   - 左上角点击 **Routes**；
   - 右上角点击 **Add routes** → 选择 **Published application**；
   - 填写：
     - **Subdomain**：`mcp`
     - **Domain**：选择你的域名（如 `123456.xyz`）
     - **Service URL**：`http://127.0.0.1:18865`
   - 保存即可，Cloudflare 会自动创建 CNAME 并开启 HTTPS。

---

## 第 4 步：把剩下的本机配置全部交给大模型自动完成（推荐）

打开 Windows 上的 **Antigravity**、**Claude Code**、**Codex** 或 **Cursor**，把下面这段提示词直接发给它（替换成你的域名与项目路径）：

```text
请帮我完成 gemini-local-mcp 的自有域名 + Cloudflare Named Tunnel 本机配置，仓库已放在 D:\project\gemini-local-mcp（如果还没克隆请先从 https://github.com/Isaac-ingrid/gemini-local-mcp 克隆）：
1. 检查并安装 cloudflared（winget 或放到 %USERPROFILE%\.gemini-local-mcp\bin\cloudflared.exe）。
2. 在仓库外初始化 %USERPROFILE%\.gemini-local-mcp\{data,workspace,bin}，把我的授权项目目录写入 data\allowed_roots.json，并按 https://mcp.<我的域名> 生成 runtime.json。
3. 我已把 Tunnel Token 存到了 %USERPROFILE%\.gemini-local-mcp\data\cf_tunnel_token.txt（如果文件不存在请提示我先自行粘进去保存，绝不要在对话里打印或回显 Token 与口令）。
4. 跑完 mcp_server 的 pytest 自检，启动 .\scripts\start-gemini-remote.ps1，帮我验证 http://127.0.0.1:18865/healthz 与 https://mcp.<我的域名>/healthz 均返回 ok。
5. 顺手在桌面创建「启动 Gemini Local MCP.lnk」双击快捷方式，并告诉我接下来去 Gemini Connected Apps 填哪个地址。
```

### 最后一步：在 Gemini App 绑定（30 秒）

1. 打开 `https://gemini.google.com` → **设置 → Connected Apps（已关联的应用）→ Add a custom app**，填入 `https://mcp.<你的域名>/mcp`。
2. 在弹出的本机 OAuth 授权页输入 `%USERPROFILE%\.gemini-local-mcp\data\owner_credentials.json` 中的 `owner_passcode` 完成授权。

**完成标志（Done when）**：`https://gemini.google.com/devmode` 显示 `32 / 32 tools`，在 `Chat` 模式发 `@Gemini Task Workspace` 调用 `workspace_brief` 能正常返回本机目录与 Git 摘要。

---

<details>
<summary><strong>如果你想手动执行第 4 步的 PowerShell 命令（展开查看）</strong></summary>

```powershell
# 1. 安装 cloudflared
winget install --id Cloudflare.cloudflared -e

# 2. 初始化私密目录并写入 Tunnel Token（支持 UTF-8 BOM）
$state = Join-Path $env:USERPROFILE ".gemini-local-mcp"
New-Item -ItemType Directory -Force "$state\data", "$state\workspace", "$state\bin" | Out-Null
Set-Content -Path "$state\data\cf_tunnel_token.txt" -Value "<粘贴你的 Tunnel Token>" -Encoding UTF8

# 3. 复制并修改 runtime.json（将 public_url 改为 https://mcp.<你的域名>）
Copy-Item .\examples\runtime.example.json "$state\runtime.json"
Copy-Item .\examples\allowed_roots.example.json "$state\data\allowed_roots.json"

# 4. 启动并验证健康检查
.\scripts\start-gemini-remote.ps1
Invoke-RestMethod http://127.0.0.1:18865/healthz
Invoke-RestMethod https://mcp.<你的域名>/healthz
```

</details>

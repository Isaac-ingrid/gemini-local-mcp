# Permanent Custom Domain + Cloudflare Named Tunnel Guide

[English](./custom-domain-cloudflare-tunnel.md) | [简体中文](./custom-domain-cloudflare-tunnel.zh-CN.md)

If you want a permanent `https://mcp.<your-domain>/mcp` endpoint for **Gemini App (Web & Mobile)** without renting a VPS or opening any inbound Windows ports, the lowest-cost setup is a budget numeric domain paired with a free **Cloudflare Named Tunnel**.

> **Division of work:** You only do Steps 1–3 in your browser (register the domain + click through Cloudflare's UI). **From Step 4 onward, hand everything local (installing `cloudflared`, writing `runtime.json`, running tests, verifying `/healthz`, and creating the desktop shortcut) to your AI coding agent.**
> - **Domain cost:** Pure 6–9 digit `.xyz` domains (e.g. `123456.xyz` or `12345678.xyz`) are commonly around **\$1 USD (~¥7 RMB) per year** at registrars like Spaceship, Porkbun, Namecheap, or Dynadot (actual checkout and renewal prices vary by registrar).
> - **Cloudflare cost:** **\$0/month** on the Free plan with automatic HTTPS; **0 inbound Windows ports**.

---

## Step 1: Register a 6–9 Digit Numeric Domain (Human)

1. Open a registrar that supports custom nameservers (e.g., Spaceship, Porkbun, Namecheap, Dynadot).
2. Search for an available **6–8 digit (or 9-digit) pure numeric `.xyz` domain** (typically priced near \$1/year).
3. Complete checkout — you do **not** need hosting, email, or paid SSL add-ons.

---

## Step 2: Add Your Domain to Cloudflare (Human)

1. Sign in to the [Cloudflare Dashboard](https://dash.cloudflare.com/).
2. In the left sidebar, click **Domains -> Overview -> Add an existing domain**, enter your domain (e.g. `123456.xyz`), and click **Continue**.
3. Pick the **Free** plan and note the two Cloudflare nameservers assigned to you.
4. Back at your domain registrar, switch DNS/Nameservers to **Custom** and paste those two Cloudflare nameservers. Wait a few minutes until Cloudflare shows **Active**.

---

## Step 3: Create the Tunnel & Route in Cloudflare (Human)

1. Open **Tunnels** directly in the Cloudflare dashboard.
2. Click **Create a tunnel** -> select **Cloudflared** -> give it a name (e.g. `gemini-local-mcp`) -> save, then copy **only the token string** after `--token eyJ...` and save it directly into `%USERPROFILE%\.gemini-local-mcp\data\cf_tunnel_token.txt` (do not paste raw tokens into chat).
3. Inside the tunnel page, configure the public route:
   - Top-left: click **Routes**;
   - Top-right: click **Add routes** -> select **Published application**;
   - Enter:
     - **Subdomain:** `mcp`
     - **Domain:** your domain (e.g. `123456.xyz`)
     - **Service URL:** `http://127.0.0.1:18865`
   - Save. Cloudflare automatically creates the proxied CNAME record and provisions HTTPS.

---

## Step 4: Let Your AI Coding Agent Finish All Local Setup (Recommended)

Open **Antigravity**, **Claude Code**, **Codex**, or **Cursor** on Windows and paste this prompt (replace `<your-domain>` and paths as needed):

```text
Finish setting up gemini-local-mcp with my custom domain + Cloudflare Named Tunnel on Windows (repo at D:\project\gemini-local-mcp, or clone https://github.com/Isaac-ingrid/gemini-local-mcp first):
1. Check/install cloudflared (via winget or into %USERPROFILE%\.gemini-local-mcp\bin\cloudflared.exe).
2. Initialize %USERPROFILE%\.gemini-local-mcp\{data,workspace,bin} outside the repo, add my project folders to data\allowed_roots.json, and write runtime.json for https://mcp.<your-domain>.
3. I have saved my Tunnel Token in %USERPROFILE%\.gemini-local-mcp\data\cf_tunnel_token.txt (if missing, pause and tell me to save it myself—never print or echo raw tokens or passcodes in chat).
4. Run pytest in mcp_server, start .\scripts\start-gemini-remote.ps1, and verify both http://127.0.0.1:18865/healthz and https://mcp.<your-domain>/healthz return ok.
5. Create a Windows Desktop double-click shortcut "Start Gemini Local MCP.lnk" and tell me the exact /mcp URL to paste into Gemini Connected Apps.
```

### Final Step: Pair Gemini App (30 seconds)

1. Open `https://gemini.google.com` -> **Settings** -> **Connected Apps** -> **Add a custom app**, enter `https://mcp.<your-domain>/mcp`.
2. Approve once on the local OAuth consent page using the `owner_passcode` in `%USERPROFILE%\.gemini-local-mcp\data\owner_credentials.json`.

**Done when:** `https://gemini.google.com/devmode` shows `32 / 32 tools` and `@Gemini Task Workspace` responds to `workspace_brief`.

---

<details>
<summary><strong>Prefer manual PowerShell commands for Step 4? (Click to expand)</strong></summary>

```powershell
# 1. Install cloudflared
winget install --id Cloudflare.cloudflared -e

# 2. Initialize private state dir & save Tunnel Token (UTF-8 with or without BOM works)
$state = Join-Path $env:USERPROFILE ".gemini-local-mcp"
New-Item -ItemType Directory -Force "$state\data", "$state\workspace", "$state\bin" | Out-Null
Set-Content -Path "$state\data\cf_tunnel_token.txt" -Value "<PASTE_YOUR_TUNNEL_TOKEN>" -Encoding UTF8

# 3. Copy templates and edit runtime.json (set public_url to https://mcp.<your-domain>)
Copy-Item .\examples\runtime.example.json "$state\runtime.json"
Copy-Item .\examples\allowed_roots.example.json "$state\data\allowed_roots.json"

# 4. Start and verify health endpoints
.\scripts\start-gemini-remote.ps1
Invoke-RestMethod http://127.0.0.1:18865/healthz
Invoke-RestMethod https://mcp.<your-domain>/healthz
```

</details>

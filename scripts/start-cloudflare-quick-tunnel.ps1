param(
    [int]$Port = 18865,
    [string]$WorkspaceRoot = "",
    [ValidateSet("http2", "quic")]
    [string]$Protocol = "http2"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DataDir = Join-Path $RepoRoot "data"
$CfPidFile = Join-Path $DataDir "cloudflared.pid"
$CfLogFile = Join-Path $DataDir "cloudflared.log"
$CfErrLogFile = Join-Path $DataDir "cloudflared.err.log"
$UrlFile = Join-Path $DataDir "public_url.txt"

if (-not (Test-Path $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
}

function Resolve-Cloudflared {
    $localBin = Join-Path $RepoRoot "bin\cloudflared.exe"
    if (Test-Path $localBin) { return $localBin }
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($candidate in @(
        "C:\Program Files (x86)\cloudflared\cloudflared.exe",
        "C:\Program Files\cloudflared\cloudflared.exe"
    )) {
        if (Test-Path $candidate) { return $candidate }
    }
    throw "cloudflared.exe not found in bin\cloudflared.exe or PATH."
}

$cfExe = Resolve-Cloudflared

# Stop any prior instance so the URL and local server stay in sync.
& (Join-Path $PSScriptRoot "stop-remote-mcp.ps1") | Out-Null
Remove-Item $CfLogFile,$CfErrLogFile,$UrlFile -Force -ErrorAction SilentlyContinue

$cfProc = Start-Process -FilePath $cfExe `
    -ArgumentList @("tunnel", "--url", "http://127.0.0.1:$Port", "--protocol", $Protocol, "--no-autoupdate") `
    -WindowStyle Hidden `
    -RedirectStandardOutput $CfLogFile `
    -RedirectStandardError $CfErrLogFile `
    -PassThru

Set-Content -Path $CfPidFile -Value "$($cfProc.Id)" -Encoding ASCII

$publicUrl = ""
for ($i = 0; $i -lt 50; $i++) {
    Start-Sleep -Milliseconds 400
    if ($cfProc.HasExited) {
        $err = if (Test-Path $CfErrLogFile) { Get-Content $CfErrLogFile -Raw } else { "" }
        throw "cloudflared exited early (code $($cfProc.ExitCode)). $err"
    }
    $combined = ""
    if (Test-Path $CfErrLogFile) { $combined += (Get-Content $CfErrLogFile -Raw -ErrorAction SilentlyContinue) }
    if (Test-Path $CfLogFile) { $combined += (Get-Content $CfLogFile -Raw -ErrorAction SilentlyContinue) }
    if ($combined -match "(https://[a-z0-9-]+\.trycloudflare\.com)") {
        $publicUrl = $Matches[1]
        break
    }
}

if (-not $publicUrl) {
    Stop-Process -Id $cfProc.Id -Force -ErrorAction SilentlyContinue
    Remove-Item $CfPidFile -Force -ErrorAction SilentlyContinue
    throw "Timed out waiting for trycloudflare.com URL. Check $CfErrLogFile"
}

Set-Content -Path $UrlFile -Value $publicUrl -Encoding ASCII
Write-Host "[cloudflared] Tunnel ready (PID $($cfProc.Id)): $publicUrl -> http://127.0.0.1:$Port"

$mcpArgs = @{
    PublicBaseUrl = $publicUrl
    Port = $Port
}
if ($WorkspaceRoot) {
    $mcpArgs["WorkspaceRoot"] = $WorkspaceRoot
}
& (Join-Path $PSScriptRoot "start-remote-mcp.ps1") @mcpArgs
Write-Host "[ready] Gemini App MCP Server URL: $publicUrl/mcp"

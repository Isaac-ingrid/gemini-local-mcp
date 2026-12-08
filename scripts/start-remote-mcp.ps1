param(
    [Parameter(Mandatory = $true)]
    [string]$PublicBaseUrl,
    [int]$Port = 18865,
    [string]$WorkspaceRoot = "",
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot "mcp_server\.venv\Scripts\python.exe"
$ServerScript = Join-Path $RepoRoot "mcp_server\remote_server.py"
$ManageScript = Join-Path $RepoRoot "mcp_server\manage_remote.py"
$DataDir = Join-Path $RepoRoot "data"
$PidFile = Join-Path $DataDir "remote_mcp.pid"
$LogFile = Join-Path $DataDir "remote_mcp.log"
$ErrLogFile = Join-Path $DataDir "remote_mcp.err.log"

if (-not $WorkspaceRoot) {
    $WorkspaceRoot = Join-Path $RepoRoot "workspace"
}
if (-not (Test-Path $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
}

$env:GEMINI_TASK_REPO_ROOT = $RepoRoot
$env:GEMINI_TASK_WORKSPACE_ROOT = $WorkspaceRoot
$env:GEMINI_TASK_DATA_DIR = $DataDir
$env:GEMINI_MCP_PUBLIC_BASE_URL = $PublicBaseUrl.TrimEnd("/")
$env:GEMINI_MCP_BIND_HOST = "127.0.0.1"
$env:GEMINI_MCP_BIND_PORT = "$Port"

# Ensure local owner passcode and fallback static OAuth client exist (strictly local).
& $PythonExe $ManageScript --public-url $env:GEMINI_MCP_PUBLIC_BASE_URL init | Out-Null

if ($Foreground) {
    Write-Host "[remote-mcp] Starting in foreground on 127.0.0.1:$Port (Public: $($env:GEMINI_MCP_PUBLIC_BASE_URL))"
    & $PythonExe $ServerScript --host 127.0.0.1 --port $Port --public-url $env:GEMINI_MCP_PUBLIC_BASE_URL
    exit $LASTEXITCODE
}

if (Test-Path $PidFile) {
    $oldPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($oldPid -and (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {
        Write-Host "[remote-mcp] Already running (PID $oldPid). Stop it first with scripts\stop-remote-mcp.ps1."
        exit 0
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

$proc = Start-Process -FilePath $PythonExe `
    -ArgumentList @($ServerScript, "--host", "127.0.0.1", "--port", "$Port", "--public-url", $env:GEMINI_MCP_PUBLIC_BASE_URL) `
    -WorkingDirectory $RepoRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $LogFile `
    -RedirectStandardError $ErrLogFile `
    -PassThru

Set-Content -Path $PidFile -Value "$($proc.Id)" -Encoding ASCII

$healthy = $false
$healthResp = $null
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 300
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/healthz" -TimeoutSec 2
        if ($resp.status -eq "ok") {
            $healthy = $true
            $healthResp = $resp
            break
        }
    } catch {}
}

if (-not $healthy) {
    Write-Error "Remote MCP server failed health check on http://127.0.0.1:$Port/healthz. Inspect $ErrLogFile"
    exit 1
}

$summaryParts = @()
if ($healthResp -and $healthResp.PSObject.Properties["version"] -and $healthResp.version) {
    $summaryParts += "v$($healthResp.version)"
}
if ($healthResp -and $healthResp.PSObject.Properties["tool_count"] -and $null -ne $healthResp.tool_count) {
    $summaryParts += "$($healthResp.tool_count) tools"
}
$healthSuffix = if ($summaryParts.Count -gt 0) { " ($($summaryParts -join ', '))" } else { "" }

Write-Host "[remote-mcp] Running (PID $($proc.Id)) on http://127.0.0.1:$Port$healthSuffix"
Write-Host "[remote-mcp] Public MCP endpoint: $($env:GEMINI_MCP_PUBLIC_BASE_URL)/mcp"
Write-Host "[remote-mcp] Local owner credentials file: $(Join-Path $DataDir 'owner_credentials.json')"

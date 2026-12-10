# RuntimeConfig selects launcher settings (tunnel/port/data_dir), NOT server policy.
# exec_profile/remote_slim_tools belong in <effective DataDir>\runtime.json or the
# GEMINI_TASK_EXEC_PROFILE / GEMINI_TASK_REMOTE_SLIM_TOOLS environment variables.
param(
    [string]$PublicUrl = "",
    [int]$Port = 0,
    [ValidateSet("", "http2", "quic")]
    [string]$Protocol = "",
    [string]$Workspace = "",
    [string]$DataDir = "",
    [string]$RuntimeConfig = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot "mcp_server\.venv\Scripts\python.exe"
$StackScript = Join-Path $RepoRoot "scripts\run_named_cf_stack.py"

if (-not (Test-Path $PythonExe)) {
    throw "Python venv not found: $PythonExe. Run 'uv sync' inside mcp_server first."
}

$argsList = @("-u", $StackScript)
if ($RuntimeConfig) { $argsList += @("--runtime-config", $RuntimeConfig) }
if ($PublicUrl) { $argsList += @("--public-url", $PublicUrl) }
if ($Port -gt 0) { $argsList += @("--port", "$Port") }
if ($Protocol) { $argsList += @("--protocol", $Protocol) }
if ($Workspace) { $argsList += @("--workspace", $Workspace) }
if ($DataDir) { $argsList += @("--data-dir", $DataDir) }

Write-Host "Starting Gemini Local MCP + Cloudflare Named Tunnel..."
Write-Host "Press Ctrl+C to stop both services cleanly."
& $PythonExe @argsList

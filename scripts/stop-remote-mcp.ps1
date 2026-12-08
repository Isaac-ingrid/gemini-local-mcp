param(
    [switch]$RevokeTokens,
    [string]$DataDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$HomeRuntime = Join-Path $env:USERPROFILE ".gemini-local-mcp\runtime.json"

if (-not $DataDir) {
    if ($env:GEMINI_TASK_DATA_DIR) {
        $DataDir = $env:GEMINI_TASK_DATA_DIR
    } elseif (Test-Path $HomeRuntime) {
        try {
            $rt = Get-Content $HomeRuntime -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($rt.data_dir) { $DataDir = $rt.data_dir }
        } catch {}
    }
}
if (-not $DataDir) {
    $homeData = Join-Path $env:USERPROFILE ".gemini-local-mcp\data"
    $DataDir = if (Test-Path $homeData) { $homeData } else { Join-Path $RepoRoot "data" }
}

$PythonExe = Join-Path $RepoRoot "mcp_server\.venv\Scripts\python.exe"
$ManageScript = Join-Path $RepoRoot "mcp_server\manage_remote.py"

foreach ($entry in @(
    @{ Name = "cloudflared"; File = (Join-Path $DataDir "cloudflared.pid") },
    @{ Name = "ssh-tunnel"; File = (Join-Path $DataDir "ssh_tunnel.pid") },
    @{ Name = "remote-mcp"; File = (Join-Path $DataDir "remote_mcp.pid") }
)) {
    if (Test-Path $entry.File) {
        $pidVal = (Get-Content $entry.File -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($pidVal -and (Get-Process -Id $pidVal -ErrorAction SilentlyContinue)) {
            Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue
            Write-Host "[$($entry.Name)] Stopped PID $pidVal"
        }
        Remove-Item $entry.File -Force -ErrorAction SilentlyContinue
    } else {
        Write-Host "[$($entry.Name)] Not running"
    }
}

if ($RevokeTokens) {
    $env:GEMINI_TASK_DATA_DIR = $DataDir
    & $PythonExe $ManageScript revoke-all
}

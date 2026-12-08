param(
    [Parameter(Mandatory = $true)]
    [string]$SshTarget,
    [int]$SshPort = 22,
    [int]$RemoteBindPort = 18765,
    [int]$LocalPort = 18865,
    [string]$IdentityFile = "",
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DataDir = Join-Path $RepoRoot "data"
$PidFile = Join-Path $DataDir "ssh_tunnel.pid"
$LogFile = Join-Path $DataDir "ssh_tunnel.log"

if (-not (Test-Path $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
}

# Bind strictly to 127.0.0.1 on the VPS so the tunnel port is never directly public.
$sshArgs = @(
    "-N",
    "-p", "$SshPort",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=3",
    "-o", "StrictHostKeyChecking=accept-new",
    "-R", "127.0.0.1:${RemoteBindPort}:127.0.0.1:${LocalPort}"
)
if ($IdentityFile) {
    $sshArgs += @("-i", $IdentityFile)
}
$sshArgs += $SshTarget

if ($Foreground) {
    Write-Host "[ssh-tunnel] Forwarding VPS 127.0.0.1:$RemoteBindPort -> local 127.0.0.1:$LocalPort via $SshTarget"
    & ssh.exe @sshArgs
    exit $LASTEXITCODE
}

if (Test-Path $PidFile) {
    $oldPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($oldPid -and (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {
        Write-Host "[ssh-tunnel] Already running (PID $oldPid). Stop it first with scripts\stop-remote-mcp.ps1."
        exit 0
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

$proc = Start-Process -FilePath "ssh.exe" `
    -ArgumentList $sshArgs `
    -WindowStyle Hidden `
    -RedirectStandardError $LogFile `
    -PassThru

Start-Sleep -Seconds 2
if ($proc.HasExited) {
    $errText = if (Test-Path $LogFile) { Get-Content $LogFile -Raw } else { "" }
    Write-Error "SSH reverse tunnel exited immediately (code $($proc.ExitCode)). $errText"
    exit 1
}

Set-Content -Path $PidFile -Value "$($proc.Id)" -Encoding ASCII
Write-Host "[ssh-tunnel] Connected (PID $($proc.Id)): VPS 127.0.0.1:$RemoteBindPort -> local 127.0.0.1:$LocalPort"

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$port = if ($env:ORCH_HTTP_PORT) { [int]$env:ORCH_HTTP_PORT } else { 22500 }
$env:PYTHONPATH = Join-Path $Root "src"
$env:ORCH_TRANSPORT = "streamable-http"
$env:ORCH_HTTP_HOST = "127.0.0.1"
$env:ORCH_HTTP_PORT = "$port"
$env:ORCH_HTTP_PATH = "/mcp"
$py = Join-Path $Root ".venv\Scripts\python.exe"

if (-not (Test-Path $py)) {
    Write-Error "Missing venv python: $py"
    exit 1
}
$pyFull = (Resolve-Path $py).Path

function Get-ListenerPids([int]$listenPort) {
    $conns = Get-NetTCPConnection -LocalPort $listenPort -State Listen -ErrorAction SilentlyContinue
    if (-not $conns) { return @() }
    return @($conns | Select-Object -ExpandProperty OwningProcess -Unique)
}

function Test-IsOurs([int]$procId) {
    try {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction Stop
        $cmd = [string]$p.CommandLine
        $exe = [string]$p.ExecutablePath
        return (($exe -and ($exe -ieq $pyFull)) -or ($cmd -and $cmd.ToLower().Contains($Root.ToLower()) -and $cmd.ToLower().Contains("orchestrator")))
    } catch {
        return $false
    }
}

# Idempotent only when the listener is THIS venv interpreter (avoids stale system-python ghosts).
$pids = Get-ListenerPids $port
if ($pids.Count -gt 0) {
    foreach ($procId in $pids) {
        if (-not (Test-IsOurs $procId)) {
            Write-Host "Reclaiming :$port from foreign PID $procId"
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        }
    }
    Start-Sleep -Milliseconds 500
    $pids = Get-ListenerPids $port
    $ours = @($pids | Where-Object { Test-IsOurs $_ })
    if ($ours.Count -gt 0) {
        Write-Host "orchmt5 already running on http://127.0.0.1:$port/mcp (PID $($ours -join ', '))"
        exit 0
    }
    # Still occupied by unknown/foreign listeners — do not start a twin.
    if ($pids.Count -gt 0) {
        Write-Error "Port $port still held by PID(s) $($pids -join ', ') after reclaim; refuse twin start."
        exit 1
    }
}

Write-Host "Starting orchmt5 on http://127.0.0.1:$port/mcp"
Set-Location $Root
& $py -m orchestrator

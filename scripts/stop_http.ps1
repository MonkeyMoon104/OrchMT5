$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$port = if ($env:ORCH_HTTP_PORT) { [int]$env:ORCH_HTTP_PORT } else { 22500 }
Write-Host "Stopping trading-orchestrator on port $port ..."

function Get-ListenPids([int]$listenPort) {
    $conns = Get-NetTCPConnection -LocalPort $listenPort -State Listen -ErrorAction SilentlyContinue
    if (-not $conns) { return @() }
    return @($conns | Select-Object -ExpandProperty OwningProcess -Unique)
}

function Get-OrchPids {
    # Any python running this repo's orchestrator module (listener or orphan twin).
    $out = @()
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue
        $rootL = $Root.ToLowerInvariant()
        foreach ($p in $procs) {
            $cmd = [string]$p.CommandLine
            if (-not $cmd) { continue }
            $c = $cmd.ToLowerInvariant()
            if ($c.Contains($rootL) -and ($c.Contains("orchestrator") -or $c.Contains("-m orchestrator"))) {
                $out += [int]$p.ProcessId
            }
        }
    } catch {}
    return @($out | Select-Object -Unique)
}

$killed = @()
for ($attempt = 1; $attempt -le 6; $attempt++) {
    $pids = @(Get-ListenPids $port) + @(Get-OrchPids)
    $pids = @($pids | Where-Object { $_ -gt 0 } | Select-Object -Unique)
    if ($pids.Count -eq 0) { break }
    foreach ($procId in $pids) {
        try {
            $p = Get-Process -Id $procId -ErrorAction Stop
            Write-Host "Killing PID $procId ($($p.ProcessName)) attempt=$attempt"
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
            $killed += $procId
        } catch {
            Write-Host "PID $procId already gone"
        }
    }
    Start-Sleep -Milliseconds (300 + 200 * $attempt)
}

$leftListen = Get-ListenPids $port
$leftOrch = Get-OrchPids
if ($leftListen.Count -gt 0 -or $leftOrch.Count -gt 0) {
    Write-Error ("Port {0} / orch still alive after stop: listen=[{1}] orch=[{2}]" -f `
        $port, ($leftListen -join ","), ($leftOrch -join ","))
    exit 1
}

if ($killed.Count -eq 0) {
    Write-Host "No listener on :$port - already stopped."
} else {
    Write-Host "Stopped. Port $port free (killed=$($killed.Count))."
}
exit 0

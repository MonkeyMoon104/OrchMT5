# End-of-session: stop orchestrator HTTP + close fleet terminal/metaeditor packages.
# Does NOT require a live orchestrator (reads config/terminals.yaml directly).
# -KeepOfficial: leave the official MetaTrader package running (satellites only).
param(
    [switch]$KeepOfficial
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$port = if ($env:ORCH_HTTP_PORT) { [int]$env:ORCH_HTTP_PORT } else { 22500 }

if ($KeepOfficial) {
    Write-Host "=== shutdown_session -KeepOfficial: stop orch :$port + satellites only ==="
    & (Join-Path $PSScriptRoot "stop_satellites.ps1") -AlsoStopOrchestrator
    Write-Host "shutdown_session DONE (official kept; orch off)."
    return
}

Write-Host "=== shutdown_session: stop orchestrator :$port + close MT packages ==="

# 1) Stop HTTP daemon
& (Join-Path $PSScriptRoot "stop_http.ps1")

# 2) Parse terminal install paths from YAML (no pyyaml required)
$yaml = Join-Path $Root "config\terminals.yaml"
if (-not (Test-Path $yaml)) {
    Write-Warning "Missing $yaml - falling back to known process names only"
}

$installDirs = New-Object System.Collections.Generic.HashSet[string]
if (Test-Path $yaml) {
    $lines = Get-Content -Path $yaml -Encoding UTF8
    foreach ($line in $lines) {
        if ($line -match '^\s*path:\s*(.+)\s*$') {
            $p = $Matches[1].Trim().Trim('"').Trim("'")
            if ($p) { [void]$installDirs.Add($p) }
        }
    }
}

function Stop-ExeInDir([string]$dir, [string]$exeName) {
    if (-not $dir -or -not (Test-Path $dir)) { return @() }
    $target = Join-Path $dir $exeName
    if (-not (Test-Path $target)) {
        $alt = Get-ChildItem -Path $dir -Filter $exeName -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($alt) { $target = $alt.FullName } else { return @() }
    }
    $norm = [System.IO.Path]::GetFullPath($target)
    $killed = @()
    try {
        $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
            Where-Object { $_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath) -ieq $norm) }
        foreach ($p in $procs) {
            Write-Host "Killing $($p.Name) PID $($p.ProcessId) ($($p.ExecutablePath))"
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
            $killed += $p.ProcessId
        }
    } catch {
        Write-Warning "Stop-ExeInDir $dir $exeName : $_"
    }
    return $killed
}

$allKilled = @()
foreach ($dir in $installDirs) {
    $allKilled += Stop-ExeInDir $dir "terminal64.exe"
    $allKilled += Stop-ExeInDir $dir "Terminal64.exe"
    $allKilled += Stop-ExeInDir $dir "metaeditor64.exe"
    $allKilled += Stop-ExeInDir $dir "MetaEditor64.exe"
}

# 3) Safety net: any remaining TerminalsMT5 / MetaTrader 5 packages from this fleet
$fleetRoots = @(
    "C:\Program Files\MetaTrader 5",
    "C:\Program Files\TerminalsMT5"
)
foreach ($root in $fleetRoots) {
    if (-not (Test-Path $root)) { continue }
    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $_.ExecutablePath -and
            ($_.Name -match '^(terminal64|metaeditor64)\.exe$') -and
            ($_.ExecutablePath.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase))
        }
    foreach ($p in $procs) {
        Write-Host "Killing leftover $($p.Name) PID $($p.ProcessId)"
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        $allKilled += $p.ProcessId
    }
}

Start-Sleep -Milliseconds 600
$left = Get-Process -Name terminal64, MetaEditor64, metaeditor64 -ErrorAction SilentlyContinue
if ($left) {
    Write-Host "Still running:"
    $left | Select-Object Id, ProcessName, Path | Format-Table -AutoSize
    Write-Warning "Some MT processes remain (may be outside fleet paths)."
} else {
    Write-Host "All fleet terminal/metaeditor packages closed."
}

Write-Host "shutdown_session DONE (orchestrator off; killed_pids=$($allKilled.Count))."

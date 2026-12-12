# Stop all fleet terminal/metaeditor packages EXCEPT official.
# Does NOT require a live orchestrator (reads config/terminals.yaml).
# Optional: -AlsoStopOrchestrator to stop HTTP :22500 after satellites.
param(
    [switch]$AlsoStopOrchestrator
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$yaml = Join-Path $Root "config\terminals.yaml"
$officialId = "official"

if (Test-Path $yaml) {
    $lines = Get-Content -Path $yaml -Encoding UTF8
    foreach ($line in $lines) {
        if ($line -match '^\s*official_terminal_id:\s*(.+)\s*$') {
            $officialId = $Matches[1].Trim().Trim('"').Trim("'")
        }
    }
}

Write-Host "=== stop_satellites: keep official='$officialId' ==="

# Parse id/path pairs (simple YAML walk)
$entries = @()
$curId = $null
$curPath = $null
$curOfficial = $false
if (Test-Path $yaml) {
    foreach ($line in Get-Content -Path $yaml -Encoding UTF8) {
        if ($line -match '^\s*-\s*id:\s*(.+)\s*$') {
            if ($curId -and $curPath) {
                $entries += [pscustomobject]@{ Id = $curId; Path = $curPath; Official = $curOfficial }
            }
            $curId = $Matches[1].Trim().Trim('"').Trim("'")
            $curPath = $null
            $curOfficial = ($curId -eq $officialId)
        }
        elseif ($line -match '^\s*path:\s*(.+)\s*$' -and $curId) {
            if (-not $curPath) {
                $curPath = $Matches[1].Trim().Trim('"').Trim("'")
            }
        }
        elseif ($line -match '^\s*official:\s*true\s*$' -and $curId) {
            $curOfficial = $true
        }
    }
    if ($curId -and $curPath) {
        $entries += [pscustomobject]@{ Id = $curId; Path = $curPath; Official = $curOfficial }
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
    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath) -ieq $norm) }
    foreach ($p in $procs) {
        Write-Host "Killing $($p.Name) PID $($p.ProcessId) ($($p.ExecutablePath))"
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        $killed += $p.ProcessId
    }
    return $killed
}

$kept = @()
$stopped = @()
foreach ($e in $entries) {
    if ($e.Official -or $e.Id -eq $officialId) {
        Write-Host "KEEP $($e.Id) @ $($e.Path)"
        $kept += $e.Id
        continue
    }
    Write-Host "STOP $($e.Id) @ $($e.Path)"
    $null = Stop-ExeInDir $e.Path "terminal64.exe"
    $null = Stop-ExeInDir $e.Path "Terminal64.exe"
    $null = Stop-ExeInDir $e.Path "metaeditor64.exe"
    $null = Stop-ExeInDir $e.Path "MetaEditor64.exe"
    $stopped += $e.Id
}

# Safety: TerminalsMT5\* only (never touch Program Files\MetaTrader 5 = official)
$satRoot = "C:\Program Files\TerminalsMT5"
if (Test-Path $satRoot) {
    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object {
            $_.ExecutablePath -and
            ($_.Name -match '^(terminal64|metaeditor64)\.exe$') -and
            ($_.ExecutablePath.StartsWith($satRoot, [System.StringComparison]::OrdinalIgnoreCase))
        }
    foreach ($p in $procs) {
        Write-Host "Killing leftover satellite $($p.Name) PID $($p.ProcessId)"
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "stop_satellites DONE kept=[$($kept -join ',')] stopped=[$($stopped -join ',')]"

if ($AlsoStopOrchestrator) {
    & (Join-Path $PSScriptRoot "stop_http.ps1")
}

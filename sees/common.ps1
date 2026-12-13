# Shared settings for the Q1 "Sees" drivers (dot-sourced).
$P = ((Resolve-Path (Join-Path $PSScriptRoot '..')).Path -replace '\\', '/')
$D = "$env:SCC_DATA_DIR/journal-2026-11-09"
$SeesCode = "$P/sees"
$SwapCode = $env:SCC_SWAP_DIR
$LedgerDir = "$P/ledger"
$XDir = $(if ($env:SCC_X_DIR) { $env:SCC_X_DIR } else { "$D/cell1/x" })
$HostPy = $(if ($env:SCC_PYTHON) { $env:SCC_PYTHON } else { 'python' })
$Pwsh = (Get-Process -Id $PID).Path
$FloorMB = 2048           # keep at least 2 GB free

function Get-FreeMB { [int]((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024) }

function Write-Log([string]$Path, [string]$Msg) {
    "$(Get-Date -Format 'yyyy-MM-ddTHH:mm:ss') $Msg" | Add-Content -Path $Path -Encoding utf8
}

function Set-ComposeEnv([string]$Lane, [string]$Out) {
    $env:SCC_LANE = $Lane
    $env:SCC_LEDGER_DIR = $LedgerDir
    $env:SCC_X_DIR = $XDir
    $env:SCC_SWAP_DIR = $SwapCode
    $env:SCC_OUT_DIR = $Out
}

# Waits until free memory is at least $NeedMB (polling every 30 s, at most $MaxMinutes);
# returns $true when reached.
function Wait-Memory([int]$NeedMB, [int]$MaxMinutes, [string]$Log) {
    $t0 = Get-Date
    while ($true) {
        $f = Get-FreeMB
        if ($f -ge $NeedMB) { Write-Log $Log "free memory $f MB >= $NeedMB MB"; return $true }
        if (((Get-Date) - $t0).TotalMinutes -ge $MaxMinutes) {
            Write-Log $Log "free memory $f MB < $NeedMB MB after $MaxMinutes min"; return $false
        }
        Start-Sleep -Seconds 30
    }
}

# The swap harness's --reuse-t0 default as frozen in run-swap.ps1, and the acceptance marker.
function Get-ReuseT0Default {
    $line = (Select-String -Path "$SwapCode/run-swap.ps1" -Pattern "\`$ReuseT0 = '(on|off)'").Matches
    $m = "$D/swap-control/run6.DONE"
    [pscustomobject]@{ run_swap_default = $(if ($line) { $line[0].Groups[1].Value } else { 'unknown' })
        run6_done = $(if (Test-Path $m) { (Get-Content $m -Raw).Trim() } else { 'absent' })
        run_swap_sha256 = (Get-FileHash "$SwapCode/run-swap.ps1" -Algorithm SHA256).Hash.ToLower() }
}

# Shared settings for the Q2 drivers (dot-sourced). No host ports: every
# runner shares its server's network namespace or reaches it on a private compose network.
$P = ((Resolve-Path (Join-Path $PSScriptRoot '..')).Path -replace '\\', '/')
$D = "$env:SCC_DATA_DIR/journal-2026-11-09"
$Q2Code = "$P/attrib"
$Q2Data = "$D/q2"
$XDir = $(if ($env:SCC_X_DIR) { $env:SCC_X_DIR } else { "$D/cell1/x" })                                   # X (package tavs) at a fixed commit
$LedgerDir = "$P/ledger"
$CorpusCode = "$P/corpus"
$MatchDir = "$P/match"
$PairsDir = "$P/pairs"
$CmpQ2Dir = "$P/cases"
$PinnedRef = 'postgis/postgis@sha256:4a43e3c3e5d55b9208240fc71db543b79c638766280c625a425bd0a2390989c4'
$Pwsh = (Get-Process -Id $PID).Path
$FloorMB = 2048            # keep at least 2 GB free
$LaneBudgetS = 8640        # 144 minutes per lane
$Lanes = @(0, 1, 2, 3, 4)
# Assumed memory per lane (added to the floor before a lane starts)
$LaneMB = @{ cell1 = 700; cell3 = 700; cell2 = 1300; attrib = 1300; extract = 700 }

function Get-FreeMB { [int]((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024) }

function Write-Log([string]$Path, [string]$Msg) {
    "$(Get-Date -Format 'yyyy-MM-ddTHH:mm:ss') $Msg" | Add-Content -Path $Path -Encoding utf8
}

function Test-Stop([string]$Root) { Test-Path "$Root/STOP" }

# Waits (polling every 30 s) until free memory is at least $NeedMB, a STOP file appears in $Root
# (returns $false) or $MaxMinutes pass (returns $false; 0 = no limit).
function Wait-Memory([int]$NeedMB, [string]$Log, [string]$Root, [int]$MaxMinutes = 0) {
    $t0 = Get-Date
    $said = $false
    while ($true) {
        $f = Get-FreeMB
        if ($f -ge $NeedMB) { Write-Log $Log "free memory $f MB >= $NeedMB MB"; return $true }
        if (Test-Stop $Root) { Write-Log $Log 'STOP file found while waiting for memory'; return $false }
        if ($MaxMinutes -gt 0 -and ((Get-Date) - $t0).TotalMinutes -ge $MaxMinutes) {
            Write-Log $Log "free memory $f MB < $NeedMB MB after $MaxMinutes min"; return $false
        }
        if (-not $said) { Write-Log $Log "free memory $f MB < $NeedMB MB; waiting"; $said = $true }
        Start-Sleep -Seconds 30
    }
}

function Read-Marker([string]$Path) {
    if (Test-Path $Path) { return (Get-Content $Path -Raw).Trim() }
    return $null
}

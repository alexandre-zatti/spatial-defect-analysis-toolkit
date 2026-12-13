# First launcher (detached): waits for the full reach scan (<Reach>/logs/reach.done holding 0),
# then runs the pools and the draw with M unset (sees.py draw, no --M: single-rule draw only, the
# multi-rule pools counted), copies the pool table to <Out>/pools-M-unset.csv and stops. Reads only
# reach results. Writes <Out>/draw.done holding the exit code (0 done; 5 reach.done not 0).
#   pwsh -NoLogo -NoProfile -NonInteractive -File launch-draw.ps1 [-Out <dir>] [-Reach <dir>]
param(
    [string]$Out = "$env:SCC_DATA_DIR/journal-2026-11-09/q1/sees",
    [string]$Reach = "$env:SCC_DATA_DIR/journal-2026-11-09/q1/reach",
    [int]$PollSeconds = 120
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/common.ps1"
New-Item -ItemType Directory -Force "$Out/logs" | Out-Null
$log = "$Out/logs/launch-draw.log"
$marker = "$Out/draw.done"
Remove-Item -Force -ErrorAction SilentlyContinue $marker
$rc = 1
try {
    Write-Log $log "waiting for $Reach/logs/reach.done (pid $PID)"
    while (-not (Test-Path "$Reach/logs/reach.done")) { Start-Sleep -Seconds $PollSeconds }
    $code = (Get-Content "$Reach/logs/reach.done" -Raw).Trim()
    Write-Log $log "reach.done = $code"
    if ($code -ne '0') { $rc = 5; throw "reach scan exit $code" }
    & $HostPy -I "$SeesCode/sees.py" draw --reach $Reach --out $Out *>> "$Out/logs/draw.log"
    if ($LASTEXITCODE -ne 0) { throw "draw exit $LASTEXITCODE" }
    Copy-Item "$Out/draw/pools.csv" "$Out/pools-M-unset.csv" -Force
    Copy-Item "$Out/draw/exclusions.csv" "$Out/exclusions-M-unset.csv" -Force
    $rc = 0
}
catch { Write-Log $log "error: $_" }
finally {
    Write-Log $log "end, exit $rc"
    Set-Content -Path $marker -Value "$rc"
}
exit $rc

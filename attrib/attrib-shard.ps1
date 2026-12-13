# Q2 attribution, one shard: pinned, before-fix and fix up (project scc-j-q2-at-<Label>), then
# `attrib.py run --shard <Shard>` on <Work>/plan.sqlite (resumable), containers removed.
# A STOP file in -StopRoot is copied to <Work>/STOP (attrib.py stops between inputs, exit 3).
# Writes <Work>/logs/shard-<Label>.done holding the exit code.
param(
    [Parameter(Mandatory)][string]$Work,
    [Parameter(Mandatory)][string]$Shard,
    [Parameter(Mandatory)][ValidatePattern('^[a-z0-9]+$')][string]$Label,
    [Parameter(Mandatory)][string]$StopRoot
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/common.ps1"
$Work = (Resolve-Path $Work).Path -replace '\\', '/'
New-Item -ItemType Directory -Force "$Work/logs" | Out-Null
$log = "$Work/logs/shard-$Label.log"
$marker = "$Work/logs/shard-$Label.done"
Remove-Item -Force -ErrorAction SilentlyContinue $marker
$compose = "$Q2Code/compose.attrib.yaml"
$project = "scc-j-q2-at-$Label"
$env:SCC_SHARD = $Label; $env:SCC_LEDGER_DIR = $LedgerDir; $env:SCC_Q2_CODE = $Q2Code
$env:SCC_X_DIR = $XDir; $env:SCC_WORK_DIR = $Work
$rc = 1
try {
    Write-Log $log "shard $Shard ($project) start, pid $PID, free $(Get-FreeMB) MB"
    if (Test-Stop $StopRoot) { Set-Content "$Work/STOP" 'stop'; $rc = 3; throw 'STOP' }
    & docker compose -p $project -f $compose up -d --wait pinned before fix *>> "$Work/logs/shard-$Label-compose.log"
    if ($LASTEXITCODE -ne 0) { throw "compose up failed" }
    & docker compose -p $project -f $compose run --rm --no-deps -T --name "$project-run" runner run --work /work --shard $Shard *>> "$Work/logs/shard-$Label-run.log"
    $rc = $LASTEXITCODE
    Write-Log $log "run exit $rc"
}
catch {
    Write-Log $log "error: $_"
    if ($rc -eq 0) { $rc = 1 }
}
finally {
    & docker compose -p $project -f $compose down -v --remove-orphans *>> "$Work/logs/shard-$Label-compose.log"
    Write-Log $log "shard $Shard end, exit $rc"
    Set-Content -Path $marker -Value "$rc"
}
exit $rc

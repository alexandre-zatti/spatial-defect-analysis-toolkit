# Q2 cell 2, one lane (cell 3's lane <Lane>): pinned up; pair list with ST_IsValid recomputed
# (validity.py); the comparison's pair sweep unchanged (scc_pairs.pairs eval --pairs, then replay on
# before-fix and fix when crashed pairs await the A verdict, then report); containers removed.
# Lane time (eval + replay wall time, the sweep's own per-seed seconds are in seeds/*.json) is
# appended to <Out>/lane-time.jsonl. Resumable (pairs.py skips finished seeds). A STOP file in
# -StopRoot is copied to <Out>/STOP (pairs.py stops between seeds, exit 3). Writes <Out>/lane.done.
# The same script with -Mode extract runs the Spatter record extraction instead (spatter_extract.py,
# every discrepancy record of the lane, no matcher verdicts), output <Out>.
param(
    [Parameter(Mandatory)][int]$Lane,
    [Parameter(Mandatory)][ValidatePattern('^[a-z0-9]+$')][string]$Label,
    [Parameter(Mandatory)][string]$RunRoot,
    [Parameter(Mandatory)][string]$Out,
    [Parameter(Mandatory)][string]$StopRoot,
    [ValidateSet('sweep', 'extract')][string]$Mode = 'sweep'
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/common.ps1"
New-Item -ItemType Directory -Force $Out | Out-Null
$Out = (Resolve-Path $Out).Path -replace '\\', '/'
$log = "$Out/lane-driver.log"
$marker = "$Out/lane.done"
Remove-Item -Force -ErrorAction SilentlyContinue $marker, "$Out/STOP"
$compose = "$Q2Code/compose.cell2.yaml"
$project = "scc-j-q2-c2-$Label"
$env:SCC_LANE = $Label; $env:SCC_PAIRS_DIR = $PairsDir; $env:SCC_MATCH_DIR = $MatchDir; $env:SCC_CMPQ2_DIR = $CmpQ2Dir
$env:SCC_Q2_CODE = $Q2Code; $env:SCC_X_DIR = $XDir; $env:SCC_RUN_ROOT = $RunRoot; $env:SCC_OUT_DIR = $Out
$rc = 1
function Invoke-Run([string[]]$CmdArgs, [string]$StepLog) {
    if (Test-Stop $StopRoot) { Set-Content "$Out/STOP" 'stop'; return 3 }
    $a = @('compose', '-p', $project, '-f', $compose, 'run', '--rm', '--no-deps', '-T', '--name', "$project-run", 'runner') + $CmdArgs
    & docker @a *>> $StepLog
    return $LASTEXITCODE
}
try {
    Write-Log $log "lane $Lane ($project, $Mode) start, pid $PID, free $(Get-FreeMB) MB"
    & docker compose -p $project -f $compose up -d --wait pinned *>> "$Out/compose.log"
    if ($LASTEXITCODE -ne 0) { throw "compose up pinned failed" }
    if ($Mode -eq 'extract') {
        $t = Get-Date
        $rc = Invoke-Run @('python', '-I', '/q2/spatter_extract.py', '--run-root', '/runs', '--out', '/out',
            '--run-label', 'q2cell3', '--seeds', "lane-$Lane/*") "$Out/extract.log"
        Write-Log $log "extract exit $rc after $([math]::Round(((Get-Date) - $t).TotalSeconds, 1)) s"
        return
    }
    if (-not (Test-Path "$Out/validity-summary.json")) {
        $t = Get-Date
        $r = Invoke-Run @('python', '-I', '/q2/validity.py', '--run-root', '/runs', '--out', '/out', '--seeds', "lane-$Lane/*") "$Out/validity.log"
        Write-Log $log "validity exit $r after $([math]::Round(((Get-Date) - $t).TotalSeconds, 1)) s"
        if ($r -ne 0) { $rc = $r; throw "validity.py failed" }
    }
    $t = Get-Date
    $rc = Invoke-Run @('python', '-m', 'scc_pairs.pairs', 'eval', '--run-root', '/runs', '--out', '/out',
        '--run-label', 'q2cell2', '--pairs', '/out/pairlist.csv', '--seeds', "lane-$Lane/*") "$Out/eval.log"
    $te = [math]::Round(((Get-Date) - $t).TotalSeconds, 1)
    @{ step = 'eval'; seconds = $te; exit = $rc; at = (Get-Date -Format s) } | ConvertTo-Json -Compress | Add-Content "$Out/lane-time.jsonl"
    Write-Log $log "eval exit $rc after $te s"
    $pending = 0
    if (Test-Path "$Out/pending-replay.txt") { $pending = [int](Get-Content "$Out/pending-replay.txt" -Raw).Trim() }
    if ($rc -eq 0 -and $pending -gt 0) {
        Write-Log $log "$pending crashed pairs await the A replay; starting before and fix"
        & docker compose -p $project -f $compose up -d --wait before fix *>> "$Out/compose.log"
        if ($LASTEXITCODE -ne 0) { throw "compose up before fix failed" }
        $t = Get-Date
        $rc = Invoke-Run @('python', '-m', 'scc_pairs.pairs', 'replay', '--out', '/out') "$Out/replay.log"
        $tr = [math]::Round(((Get-Date) - $t).TotalSeconds, 1)
        @{ step = 'replay'; seconds = $tr; exit = $rc; at = (Get-Date -Format s) } | ConvertTo-Json -Compress | Add-Content "$Out/lane-time.jsonl"
        Write-Log $log "replay exit $rc after $tr s"
        & docker compose -p $project -f $compose rm -sf before fix *>> "$Out/compose.log"
    }
    $r = Invoke-Run @('python', '-m', 'scc_pairs.pairs', 'report', '--out', '/out') "$Out/report.log"
    Write-Log $log "report exit $r"
    if ($rc -eq 0) { $rc = $r }
}
catch {
    Write-Log $log "error: $_"
    if ($rc -eq 0) { $rc = 1 }
}
finally {
    & docker compose -p $project -f $compose down -v --remove-orphans *>> "$Out/compose.log"
    Write-Log $log "lane $Lane end, exit $rc"
    Set-Content -Path $marker -Value "$rc"
}
exit $rc

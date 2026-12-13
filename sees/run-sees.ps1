# Q1 "Sees" runs (second launcher; start it detached with Start-Process). Steps:
#  1. with -M: the draw again with that M (sees.py draw --M; the single-rule draw is the same as
#     the M-unset draw, multi-rule inputs are added); without -M the existing draw is used
#  2. plan (chunks of -Chunk inputs; chunks already planned are kept, so a rerun resumes)
#  3. lanes s1..s<MaxLanes> (run-lane.ps1, detached): a lane starts only when free memory is at
#     least -NeedMB (the 2 GB floor plus the lane), checked before each lane; lanes claim chunks
#     in order (classes without crashes first, A and Crash1594 last)
#  4. when every chunk is done: attribution (container, project scc-j-sees-att) and measures
# A file <Out>/STOP stops lanes between steps. Marker <Out>/sees.done holds the exit code
# (0 done; 2 chunks left undone; 3 stopped; 1 error). Logs in <Out>/logs.
#   pwsh -NoLogo -NoProfile -NonInteractive -File run-sees.ps1 -M <n> -MaxLanes <n>
#        [-Out <dir>] [-Reach <dir>] [-Only <file of input_keys>] [-Chunk 6] [-NeedMB 2700]
param(
    [Nullable[int]]$M = $null,
    [Parameter(Mandatory)][ValidateRange(1, 8)][int]$MaxLanes,
    [string]$Out = "$env:SCC_DATA_DIR/journal-2026-11-09/q1/sees",
    [string]$Reach = "$env:SCC_DATA_DIR/journal-2026-11-09/q1/reach",
    [string]$Only = '',
    [int]$Chunk = 6,
    [int]$NeedMB = 2700,
    [int]$LaneWaitMinutes = 720
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/common.ps1"
New-Item -ItemType Directory -Force "$Out/logs" | Out-Null
$Out = (Resolve-Path $Out).Path -replace '\\', '/'
$log = "$Out/logs/run-sees.log"
$marker = "$Out/sees.done"
Remove-Item -Force -ErrorAction SilentlyContinue $marker
$rc = 1
try {
    Write-Log $log "run-sees start pid $PID M=$M MaxLanes=$MaxLanes Out=$Out Reach=$Reach Only=$Only"
    Write-Log $log "reuse-t0 default: $((Get-ReuseT0Default) | ConvertTo-Json -Compress)"
    if ($null -ne $M) {
        & $HostPy -I "$SeesCode/sees.py" draw --reach $Reach --out $Out --M $M *>> "$Out/logs/draw-M.log"
        if ($LASTEXITCODE -ne 0) { throw "draw failed" }
    }
    if (-not (Test-Path "$Out/draw/drawn.jsonl")) { throw "no draw in $Out/draw" }
    $pa = @('-I', "$SeesCode/sees.py", 'plan', '--out', $Out, '--chunk', "$Chunk")
    if ($Only) { $pa += @('--only', $Only) }
    & $HostPy @pa *>> "$Out/logs/plan.log"
    if ($LASTEXITCODE -ne 0) { throw "plan failed" }
    # claims left by an interrupted earlier run (no lane runs now)
    Get-ChildItem -Directory "$Out/chunks" -Filter 'c*' | Where-Object {
        (Test-Path "$($_.FullName)/claim") -and -not (Test-Path "$($_.FullName)/done") } |
        ForEach-Object { Remove-Item -Recurse -Force "$($_.FullName)/claim"; Write-Log $log "released $($_.Name)" }
    $procs = @{}
    $t0 = Get-Date
    for ($i = 1; $i -le $MaxLanes; $i++) {
        if ($i -gt 1) { Start-Sleep -Seconds 90 }      # let the previous lane's servers settle
        # wait for memory while chunks are left unclaimed and some lane runs (or none started)
        $go = $false
        while ($true) {
            if (Test-Path "$Out/STOP") { break }
            $left = @(Get-ChildItem -Directory "$Out/chunks" -Filter 'c*' | Where-Object {
                    -not (Test-Path "$($_.FullName)/claim") -and -not (Test-Path "$($_.FullName)/done") })
            if ($left.Count -eq 0) { break }
            if ($procs.Count -gt 0 -and -not ($procs.Values | Where-Object { -not $_.HasExited })) { break }
            $f = Get-FreeMB
            if ($f -ge $NeedMB) { Write-Log $log "free memory $f MB >= $NeedMB MB"; $go = $true; break }
            if ($procs.Count -eq 0 -and ((Get-Date) - $t0).TotalMinutes -ge $LaneWaitMinutes) { break }
            Start-Sleep -Seconds 30
        }
        if (-not $go) {
            if ($procs.Count -eq 0 -and -not (Test-Path "$Out/STOP") -and $left.Count -gt 0) {
                throw "no lane could start (memory)" }
            break
        }
        $lane = "s$i"
        $p = Start-Process -FilePath $Pwsh -PassThru -WindowStyle Hidden `
            -RedirectStandardOutput "$Out/logs/lane-$lane.out.log" -RedirectStandardError "$Out/logs/lane-$lane.err.log" `
            -ArgumentList @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', "$SeesCode/run-lane.ps1",
                '-Lane', $lane, '-Out', $Out, '-NeedMB', "$NeedMB")
        $procs[$lane] = $p
        Write-Log $log "lane $lane started pid $($p.Id)"
    }
    foreach ($k in $procs.Keys) { $procs[$k].WaitForExit(); Write-Log $log "lane $k exited" }
    $undone = @(Get-ChildItem -Directory "$Out/chunks" -Filter 'c*' | Where-Object { -not (Test-Path "$($_.FullName)/done") })
    if (Test-Path "$Out/STOP") { $rc = 3; throw "stopped" }
    if ($undone.Count -gt 0) { $rc = 2; throw "$($undone.Count) chunks not done" }
    if (-not (Wait-Memory ($FloorMB + 400) $LaneWaitMinutes $log)) { throw "no memory for attribution" }
    Set-ComposeEnv 'att' $Out
    & docker compose -p scc-j-sees-att -f "$SeesCode/compose.yaml" up -d --wait pinned *>> "$Out/logs/attribute.log"
    & docker compose -p scc-j-sees-att -f "$SeesCode/compose.yaml" run --rm --name scc-j-sees-att-run runner attribute --out /out *>> "$Out/logs/attribute.log"
    $ar = $LASTEXITCODE
    & docker compose -p scc-j-sees-att -f "$SeesCode/compose.yaml" down --remove-orphans *>> "$Out/logs/attribute.log"
    if ($ar -ne 0) { throw "attribute exit $ar" }
    & $HostPy -I "$SeesCode/sees.py" measures --out $Out *>> "$Out/logs/measures.log"
    if ($LASTEXITCODE -ne 0) { throw "measures failed" }
    $rc = 0
}
catch {
    Write-Log $log "error: $_"
}
finally {
    Write-Log $log "run-sees end, exit $rc"
    Set-Content -Path $marker -Value "$rc"
}
exit $rc

# One lane of the Q1 "Sees" runs. Starts this lane's pinned server (compose project
# scc-j-sees-<Lane>) and the swap harness's database ($SCC_SWAP_DIR/db.ps1, scc-j-swap-<Lane>-db),
# then claims chunks <Out>/chunks/cNNNN in order (a claim is the directory cNNNN/claim, created
# atomically) and runs per chunk: prepare, oracle 1, oracles 2-4 in context copies, then in
# context fillers ($SCC_SWAP_DIR/run-swap.ps1, its --reuse-t0 default, -Resume when the context
# has output). A finished chunk gets cNNNN/done. Free memory is checked before the lane starts
# (at least -NeedMB free: the 2 GB floor plus the lane). A file <Out>/STOP stops between steps
# (exit 3). Writes <Out>/logs/lane-<Lane>.done holding the exit code; removes its containers.
#   pwsh -NoLogo -NoProfile -NonInteractive -File run-lane.ps1 -Lane s1 -Out <dir>
param(
    [Parameter(Mandatory)][ValidatePattern('^s[0-9]{1,2}$')][string]$Lane,
    [Parameter(Mandatory)][string]$Out,
    [int]$NeedMB = 2700,
    [int]$WaitMinutes = 30
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/common.ps1"
$Out = (Resolve-Path $Out).Path -replace '\\', '/'
New-Item -ItemType Directory -Force "$Out/logs" | Out-Null
$log = "$Out/logs/lane-$Lane.log"
$marker = "$Out/logs/lane-$Lane.done"
Remove-Item -Force -ErrorAction SilentlyContinue $marker
$compose = "$SeesCode/compose.yaml"
$project = "scc-j-sees-$Lane"
$rc = 1

function Invoke-Runner([string[]]$SeesArgs, [string]$StepLog) {
    $a = @('compose', '-p', $project, '-f', $compose, 'run', '--rm', '--name', "scc-j-sees-$Lane-run",
        'runner') + $SeesArgs
    & docker @a *>> $StepLog
    return $LASTEXITCODE
}

try {
    Write-Log $log "lane $Lane start, pid $PID; reuse-t0 default $((Get-ReuseT0Default) | ConvertTo-Json -Compress)"
    if (-not (Wait-Memory $NeedMB $WaitMinutes $log)) { $rc = 4; throw "not enough free memory" }
    Set-ComposeEnv $Lane $Out
    & docker compose -p $project -f $compose up -d --wait pinned *>> "$Out/logs/lane-$Lane-compose.log"
    if ($LASTEXITCODE -ne 0) { throw "compose up failed" }
    & $Pwsh -NoLogo -NoProfile -NonInteractive -File "$SwapCode/db.ps1" -Action start -Lane $Lane *>> $log
    if ($LASTEXITCODE -ne 0) { throw "swap database start failed" }
    Write-Log $log "servers up; free memory $(Get-FreeMB) MB"
    while ($true) {
        if (Test-Path "$Out/STOP") { Write-Log $log 'STOP file found'; $rc = 3; break }
        $chunk = $null
        foreach ($c in (Get-ChildItem -Directory "$Out/chunks" -Filter 'c*' | Sort-Object Name)) {
            if (Test-Path "$($c.FullName)/done") { continue }
            try { New-Item -ItemType Directory -Path "$($c.FullName)/claim" -ErrorAction Stop | Out-Null }
            catch { continue }
            Set-Content -Path "$($c.FullName)/claim/lane" -Value "$Lane $PID"
            $chunk = $c.Name; break
        }
        if (-not $chunk) { Write-Log $log 'no chunk left'; $rc = 0; break }
        $cd = "$Out/chunks/$chunk"
        $clog = "$cd/run.log"
        $tim = [ordered]@{ chunk = $chunk; lane = $Lane }
        $ok = $true
        foreach ($step in @('prepare', 'oracle1')) {
            if (Test-Path "$Out/STOP") { $ok = $false; break }
            $t = Get-Date
            $r = Invoke-Runner @($step, '--out', '/out', '--chunk', "chunks/$chunk") $clog
            $tim[$step] = [math]::Round(((Get-Date) - $t).TotalSeconds, 1)
            if ($r -ne 0) { Write-Log $log "$chunk $step exit $r"; $ok = $false; break }
        }
        if ($ok) {
            foreach ($ctx in @('copies', 'fillers')) {
                if (Test-Path "$Out/STOP") { $ok = $false; break }
                $so = "$cd/swap-$ctx"
                if ((Test-Path "$so/swap.DONE") -and ((Get-Content "$so/swap.DONE" -Raw).Trim() -eq '0')) { continue }
                $sa = @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', "$SwapCode/run-swap.ps1",
                    '-Lane', $Lane, '-Inputs', "$cd/inputs.jsonl", '-Out', $so, '-Context', $ctx)
                if (Test-Path "$so/inputs-done.jsonl") { $sa += '-Resume' }
                $t = Get-Date
                & $Pwsh @sa *>> "$cd/swap-$ctx.log"
                $r = $LASTEXITCODE
                $tim["swap_$ctx"] = [math]::Round(((Get-Date) - $t).TotalSeconds, 1)
                if ($r -ne 0) { Write-Log $log "$chunk swap $ctx exit $r"; $ok = $false; break }
            }
        }
        $tim['ok'] = $ok
        ($tim | ConvertTo-Json -Compress) | Add-Content -Path "$cd/timing.jsonl" -Encoding utf8
        if ($ok) {
            Set-Content -Path "$cd/done" -Value (Get-Date -Format s)
            Write-Log $log "$chunk done $($tim | ConvertTo-Json -Compress)"
        }
        else {
            Remove-Item -Recurse -Force "$cd/claim"      # released for a later run
            if (Test-Path "$Out/STOP") { $rc = 3; break }
            $rc = 2; break
        }
    }
}
catch {
    Write-Log $log "error: $_"
    if ($rc -eq 1 -or $rc -eq 0) { $rc = 1 }
}
finally {
    Set-ComposeEnv $Lane $Out
    & docker compose -p $project -f $compose down --remove-orphans *>> "$Out/logs/lane-$Lane-compose.log"
    & $Pwsh -NoLogo -NoProfile -NonInteractive -File "$SwapCode/db.ps1" -Action stop -Lane $Lane *>> $log
    Write-Log $log "lane $Lane end, exit $rc"
    Set-Content -Path $marker -Value "$rc"
}
exit $rc

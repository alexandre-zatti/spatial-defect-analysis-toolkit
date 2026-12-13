# Q1 reach scan launcher, meant to run detached. Plans the queues on the
# host, starts the E3 prep chain (prep-chain.ps1, own pinned server) and up to -MaxLanes lanes
# (compose projects scc-j-reach-l<i>: pinned, before-fix, fix), each only when the free
# physical memory is at least -ReserveMB + -LaneMB (checked before each lane or prep start; a
# lane that cannot start waits here). Lanes take shards in order: known (slice only), then
# Spatter, then E3 once queue-e3.sqlite exists. Resumable (per-shard result files); a file STOP
# in -Out stops the runners between inputs and this launcher. Ends with `reach.py report`, takes
# its containers down and writes <Out>/logs/reach.done holding the exit code (0 = every shard
# finished and the report ran).
param(
  [string]$Out = "$env:SCC_DATA_DIR/journal-2026-11-09/q1/reach",
  [switch]$Slice,
  [int]$MaxLanes = 4,
  [int]$Shards = 12,
  [int]$ReserveMB = 2048,
  [int]$LaneMB = 900,
  [int]$PrepMB = 600
)
$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$f = Join-Path $here "compose.yaml"
$py = $(if ($env:SCC_PYTHON) { $env:SCC_PYTHON } else { 'python' })
$pwsh = (Get-Process -Id $PID).Path
$logs = Join-Path $Out "logs"
$marker = Join-Path $logs "reach.done"
New-Item -ItemType Directory -Force $logs | Out-Null
Remove-Item -Force -ErrorAction SilentlyContinue $marker
$env:SCC_LEDGER_DIR = Join-Path $here '..' 'ledger'
$env:SCC_CORPUS_CODE = Join-Path $here '..' 'corpus'
$env:SCC_CDATA = "$env:SCC_DATA_DIR/journal-2026-11-09/q1/corpus"
if (-not $env:SCC_X_DIR) { throw 'set SCC_X_DIR to the folder that holds the tavs package' }
$env:SCC_OUT_DIR = $Out
function Log($m) { "$(Get-Date -Format s) $m" | Add-Content (Join-Path $logs "launcher.log") }
function FreeMB { [math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024) }
function Stopped { Test-Path (Join-Path $Out "STOP") }
$code = 0
$lanes = [ordered]@{}
$prep = $null
try {
  Log "launcher pid $PID; slice=$Slice maxlanes=$MaxLanes shards=$Shards reserve=$ReserveMB lane=$LaneMB"
  $sample = if ($Slice) { @("--sample", "300") } else { @() }
  $e3sample = if ($Slice) { @("--sample", "400") } else { @() }
  if (-not (Test-Path (Join-Path $Out "queue-spatter.sqlite"))) {
    & $py -I (Join-Path $here "reach.py") plan-spatter --out $Out @sample *>> (Join-Path $logs "plan.log")
    Log "plan-spatter exit $LASTEXITCODE"
    if ($LASTEXITCODE -ne 0) { throw "plan-spatter failed" }
  }
  if (-not (Test-Path (Join-Path $Out "prep/o1check-todo.jsonl"))) {
    & $py -I (Join-Path $here "reach.py") plan-e3-pre --out $Out @e3sample *>> (Join-Path $logs "plan.log")
    Log "plan-e3-pre exit $LASTEXITCODE"
    if ($LASTEXITCODE -ne 0) { throw "plan-e3-pre failed" }
  }
  $jobs = New-Object System.Collections.ArrayList
  if ($Slice) {
    if (-not (Test-Path (Join-Path $Out "queue-known.sqlite"))) {
      & $py -I (Join-Path $here "reach.py") plan-known --out $Out *>> (Join-Path $logs "plan.log")
      Log "plan-known exit $LASTEXITCODE"
    }
    [void]$jobs.Add(@{part = "known"; s = 0; n = 1; tries = 0})
  }
  $k = if ($Slice) { 2 } else { $Shards }
  foreach ($p in @("spatter", "e3")) { for ($s = 0; $s -lt $k; $s++) { [void]$jobs.Add(@{part = $p; s = $s; n = $k; tries = 0}) } }
  # drop shards already finished in an earlier launch
  $keep = New-Object System.Collections.ArrayList
  foreach ($j in $jobs) {
    if (-not (Test-Path (Join-Path $Out ("results/{0}-{1:d2}of{2:d2}.done" -f $j.part, $j.s, $j.n)))) { [void]$keep.Add($j) }
  }
  $jobs = $keep
  $prepDone = Join-Path $logs "prep.done"
  $failed = 0
  while ($true) {
    if (Stopped) { Log "STOP file found"; break }
    $prepState = if (Test-Path $prepDone) { (Get-Content $prepDone -Raw).Trim() } else { "" }
    $e3Ready = (Test-Path (Join-Path $Out "queue-e3.sqlite")) -and ($prepState -eq "0")
    $e3Blocked = ($prepState -ne "" -and $prepState -ne "0")
    # finished runs
    foreach ($ln in $lanes.Values) {
      if ($null -ne $ln.proc -and $ln.proc.HasExited) {
        $j = $ln.job; $x = $ln.proc.ExitCode
        Log "$($ln.id) $($j.part) $($j.s)/$($j.n) exit $x"
        if ($x -ne 0 -and $x -ne 3) {
          $j.tries++
          if ($j.tries -lt 2) { [void]$jobs.Insert(0, $j) } else { $failed++ }
        }
        $ln.proc = $null; $ln.job = $null
      }
    }
    # E3 prep chain: after the first lane, when memory allows
    if ($null -eq $prep -and -not (Test-Path $prepDone) -and $lanes.Count -ge 1) {
      $fm = FreeMB
      if ($fm -ge $ReserveMB + $PrepMB) {
        $prep = Start-Process -FilePath $pwsh -ArgumentList @("-NoLogo", "-NoProfile", "-NonInteractive", "-File", (Join-Path $here "prep-chain.ps1"), "-Out", $Out, "-Py", "`"$py`"") `
          -RedirectStandardOutput (Join-Path $logs "prep-chain.out.log") -RedirectStandardError (Join-Path $logs "prep-chain.err.log") -WindowStyle Hidden -PassThru
        $null = $prep.Handle
        Log "prep chain pid $($prep.Id) (free $fm MB)"
      }
    }
    $ready = @($jobs | Where-Object { $_.part -ne "e3" -or $e3Ready })
    # start a lane when ready work waits, no lane is idle and memory allows
    $idle = @($lanes.Values | Where-Object { $null -eq $_.proc -and -not $_.down })
    if ($ready.Count -gt $idle.Count -and $lanes.Count -lt $MaxLanes) {
      $fm = FreeMB
      if ($fm -ge $ReserveMB + $LaneMB) {
        $id = "l$($lanes.Count)"
        $env:SCC_LANE = $id
        docker compose -f $f up -d --wait pinned before fix *>> (Join-Path $logs "compose-$id.log")
        Log "lane $id up (exit $LASTEXITCODE, free before $fm MB, after $(FreeMB) MB)"
        $lanes[$id] = @{id = $id; proc = $null; job = $null; down = $false}
      }
    }
    # assign shards to idle lanes
    foreach ($ln in $lanes.Values) {
      if ($null -ne $ln.proc -or $ln.down) { continue }
      $j = $jobs | Where-Object { $_.part -ne "e3" -or $e3Ready } | Select-Object -First 1
      if ($null -eq $j) { continue }
      $jobs.Remove($j)
      $tag = "{0}-{1}-{2:d2}" -f $ln.id, $j.part, $j.s
      $cmd = "`$env:SCC_LANE='$($ln.id)'; docker compose -f '$f' run --rm --name scc-j-reach-$($ln.id)-run runner python /reach/reach.py run --out /out --part $($j.part) --shard $($j.s)/$($j.n); exit `$LASTEXITCODE"
      $ln.proc = Start-Process -FilePath $pwsh -ArgumentList @("-NoLogo", "-NoProfile", "-NonInteractive", "-Command", $cmd) `
        -RedirectStandardOutput (Join-Path $logs "$tag.out.log") -RedirectStandardError (Join-Path $logs "$tag.err.log") -WindowStyle Hidden -PassThru
      $null = $ln.proc.Handle
      $ln.job = $j
      Log "$($ln.id) starts $($j.part) $($j.s)/$($j.n) pid $($ln.proc.Id)"
    }
    $running = @($lanes.Values | Where-Object { $null -ne $_.proc })
    $ready = @($jobs | Where-Object { $_.part -ne "e3" -or $e3Ready })
    if ($jobs.Count -eq 0 -and $running.Count -eq 0) { Log "all shards finished"; break }
    if ($e3Blocked -and $running.Count -eq 0 -and $ready.Count -eq 0) { Log "E3 prep failed ($prepState); stopping"; $code = 4; break }
    # lanes with nothing left to do go down early (E3 shards wait for prep: keep lanes then)
    if ($jobs.Count -eq 0) {
      foreach ($ln in @($lanes.Values | Where-Object { $null -eq $_.proc -and -not $_.down })) {
        $env:SCC_LANE = $ln.id
        docker compose -f $f down *>> (Join-Path $logs "compose-$($ln.id).log")
        $ln.down = $true
        Log "lane $($ln.id) down early"
      }
    }
    Start-Sleep -Seconds 15
  }
  foreach ($ln in $lanes.Values) { if ($null -ne $ln.proc) { $ln.proc.WaitForExit(); Log "$($ln.id) exit $($ln.proc.ExitCode) after stop" } }
  if ($null -ne $prep -and -not $prep.HasExited) { $prep.WaitForExit() }
  if (Stopped) { $code = 3 }
  elseif ($failed -gt 0 -and $code -eq 0) { $code = 5 }
  & $py -I (Join-Path $here "reach.py") report --out $Out *> (Join-Path $logs "report.log")
  Log "report exit $LASTEXITCODE"
  if ($LASTEXITCODE -ne 0 -and $code -eq 0) { $code = $LASTEXITCODE }
} catch {
  Log "launcher error: $_"
  $code = 99
} finally {
  foreach ($ln in $lanes.Values) {
    $env:SCC_LANE = $ln.id
    docker compose -f $f down *>> (Join-Path $logs "compose-$($ln.id).log")
    Log "lane $($ln.id) down (exit $LASTEXITCODE)"
  }
  Set-Content -Path $marker -Value "$code"
}

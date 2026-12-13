# Full rule validation, detached. Two lanes (shards 0/2 and 1/2), each
# with its own pinned, before-fix and fix servers (compose project scc-j-ledger-s<i>), then
# `finish` (reruns of rejected known positives and accepted negatives, O2 exact recheck,
# confusion table) on lane 0's servers. Removes its containers at the end and writes
# <out>/logs/validation.done holding the exit code (0 only if both lanes and finish exit 0).
# Inputs: <out>/inputs/{known,negatives}.jsonl from scc_ledger/sets.py.
param(
  [string]$Out = "$env:SCC_DATA_DIR/journal-2026-11-09/validation",
  [int]$Shards = 2
)
$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$f = Join-Path $here "compose.yaml"
$logs = Join-Path $Out "logs"
$marker = Join-Path $logs "validation.done"
New-Item -ItemType Directory -Force $logs | Out-Null
Remove-Item -Force -ErrorAction SilentlyContinue $marker
if (-not $env:SCC_X_DIR) { throw 'set SCC_X_DIR to the folder that holds the tavs package' }
$env:SCC_OUT_DIR = $Out
$code = 0
function Log($m) { "$(Get-Date -Format s) $m" | Add-Content (Join-Path $logs "validation.launcher.log") }
try {
  for ($i = 0; $i -lt $Shards; $i++) {
    $env:SCC_SHARD = "$i"
    docker compose -f $f up -d --wait pinned before fix *>> (Join-Path $logs "compose.log")
    Log "shard $i servers up (exit $LASTEXITCODE)"
  }
  $procs = @()
  for ($i = 0; $i -lt $Shards; $i++) {
    $cmd = "`$env:SCC_SHARD='$i'; docker compose -f '$f' run --rm --name scc-j-ledger-s$i-run runner python -m scc_ledger.validate run --out /out --shard $i/$Shards --no-finish; exit `$LASTEXITCODE"
    $p = Start-Process -FilePath (Get-Process -Id $PID).Path `
      -ArgumentList @("-NoLogo", "-NoProfile", "-NonInteractive", "-Command", $cmd) `
      -RedirectStandardOutput (Join-Path $logs "shard$i.out.log") `
      -RedirectStandardError (Join-Path $logs "shard$i.err.log") -WindowStyle Hidden -PassThru
    $null = $p.Handle
    $procs += $p
    Log "shard $i runner pid $($p.Id)"
  }
  foreach ($p in $procs) { $p.WaitForExit(); Log "pid $($p.Id) exit $($p.ExitCode)"; if ($p.ExitCode -ne 0) { $code = $p.ExitCode } }
  $env:SCC_SHARD = "0"
  docker compose -f $f run --rm --name scc-j-ledger-s0-finish runner python -m scc_ledger.validate finish --out /out *> (Join-Path $logs "finish.log")
  Log "finish exit $LASTEXITCODE"
  if ($LASTEXITCODE -ne 0 -and $code -eq 0) { $code = $LASTEXITCODE }
} catch {
  Log "launcher error: $_"
  $code = 99
} finally {
  for ($i = 0; $i -lt $Shards; $i++) {
    $env:SCC_SHARD = "$i"
    docker compose -f $f down *>> (Join-Path $logs "compose.log")
    Log "shard $i down (exit $LASTEXITCODE)"
  }
  Set-Content -Path $marker -Value "$code"
}

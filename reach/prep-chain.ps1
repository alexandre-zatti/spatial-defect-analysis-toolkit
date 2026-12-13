# E3 prep chain (started by launch.ps1): pinned-only server (compose project scc-j-reach-prep),
# `reach.py prep` in the runner, then the host step `reach.py plan-e3`; servers down; writes
# <Out>/logs/prep.done holding the exit code.
param([string]$Out, [string]$Py)
$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$f = Join-Path $here "compose.yaml"
$logs = Join-Path $Out "logs"
$marker = Join-Path $logs "prep.done"
function Log($m) { "$(Get-Date -Format s) $m" | Add-Content (Join-Path $logs "prep-chain.log") }
$code = 0
try {
  $env:SCC_LANE = "prep"
  docker compose -f $f up -d --wait pinned *>> (Join-Path $logs "compose-prep.log")
  Log "prep server up (exit $LASTEXITCODE)"
  docker compose -f $f run --rm --no-deps --name scc-j-reach-prep-run runner python /reach/reach.py prep --out /out *>> (Join-Path $logs "prep.log")
  $code = $LASTEXITCODE
  Log "prep exit $code"
  if ($code -eq 0) {
    & $Py -I (Join-Path $here "reach.py") plan-e3 --out $Out *>> (Join-Path $logs "plan-e3.log")
    $code = $LASTEXITCODE
    Log "plan-e3 exit $code"
  }
} catch {
  Log "prep chain error: $_"
  $code = 99
} finally {
  $env:SCC_LANE = "prep"
  docker compose -f $f down *>> (Join-Path $logs "compose-prep.log")
  Log "prep server down (exit $LASTEXITCODE)"
  Set-Content -Path $marker -Value "$code"
}

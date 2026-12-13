# Q2 post-chain checks (q2post.py), meant to run detached:
#   pwsh -NoLogo -NoProfile -NonInteractive -File run.ps1 [-Smoke] [-Steps ...] [-Lanes ...]
# Steps, in order (each writes <Out>/markers/<step>.done holding its exit code):
#   plan      host: q2post.py plan (step-1 flags, step-2 queues with the pair-set and key-set
#             checks against pairlist.csv, pairs.csv and evals.jsonl, step-3 representatives)
#   b-errors  check 1 in the runner (pinned server)
#   reach     check 2 in the runner, one runner per lane in -Lanes, in turn (pinned server)
#   replay    check 3 in the runner (pinned and the GEOS-main server tavs-geos:fix-2c8e04fa)
#   report    host: q2post.py report
# Containers: compose project scc-j-q2post-<label> (label full, or smoke with -Smoke), at most
# pinned + fix + one runner at a time; pinned starts before the first container step, fix only
# before replay, each start gated on free physical memory >= -NeedMB (waits up to -WaitMinutes,
# then the step fails with exit 4). Everything is taken down at the end (down -v).
# -Smoke: <Out>/smoke, plan --smoke (step 2 on lane 0's first seed), steps plan, reach, report.
# A file STOP in <Out> stops the runners between items and this script between steps (exit 3).
# While a runner works, `docker stats` of the project's containers and the free memory are
# sampled every -SampleSeconds into <Out>/logs/mem.log; each step's peak goes to the run log.
# Writes <Out>/markers/q2post.done holding the overall exit code (0 = every step exited 0).
param(
  [string]$Out = "$env:SCC_DATA_DIR/journal-2026-11-09/q2post",
  [switch]$Smoke,
  [string[]]$Steps = @("plan", "b-errors", "reach", "replay", "report"),
  [int[]]$Lanes = @(0, 1, 2, 3, 4),
  [int]$NeedMB = 3584,
  [int]$WaitMinutes = 30,
  [int]$SampleSeconds = 15
)
$ErrorActionPreference = "Continue"
$here = (Split-Path -Parent $MyInvocation.MyCommand.Path) -replace '\\', '/'
. "$here/../attrib/common.ps1"      # Get-FreeMB, Write-Log, Wait-Memory, Test-Stop, $XDir, $LedgerDir
$py = $(if ($env:SCC_PYTHON) { $env:SCC_PYTHON } else { 'python' })
$code = "$here/q2post.py"
$compose = "$here/compose.q2post.yaml"
if ($Smoke) {
  $Out = "$Out/smoke"
  if (-not $PSBoundParameters.ContainsKey("Steps")) { $Steps = @("plan", "reach", "report") }
  if (-not $PSBoundParameters.ContainsKey("Lanes")) { $Lanes = @(0) }
}
$label = if ($Smoke) { "smoke" } else { "full" }
$project = "scc-j-q2post-$label"
New-Item -ItemType Directory -Force "$Out/logs", "$Out/markers" | Out-Null
$Out = (Resolve-Path $Out).Path -replace '\\', '/'
$log = "$Out/logs/run.log"
$memlog = "$Out/logs/mem.log"
Remove-Item -Force -ErrorAction SilentlyContinue "$Out/markers/q2post.done"
$env:SCC_LABEL = $label; $env:SCC_LEDGER_DIR = $LedgerDir; $env:SCC_Q2POST_CODE = $here
$env:SCC_X_DIR = $XDir; $env:SCC_WORK_DIR = $Out

function To-MB([string]$s) {
  if ($s -match '^\s*([\d.]+)\s*([KMG]i?B|B)') {
    $v = [double]$Matches[1]
    switch -regex ($Matches[2]) { '^K' { return $v / 1024 } '^M' { return $v } '^G' { return $v * 1024 } default { return $v / 1MB } }
  }
  return 0
}

# One memory sample: total MB of this project's containers and free MB; appended to mem.log.
function Sample-Mem([string]$Tag) {
  $lines = & docker stats --no-stream --format "{{.Name}}|{{.MemUsage}}" 2>$null | Where-Object { $_ -like "$project-*" }
  $tot = 0.0
  foreach ($l in $lines) { $tot += To-MB (($l -split '\|')[1] -split '/')[0] }
  $free = Get-FreeMB
  "$(Get-Date -Format s) [$Tag] containers $([math]::Round($tot)) MB, free $free MB; $($lines -join '; ')" | Add-Content -Path $memlog -Encoding utf8
  return @{ tot = $tot; free = $free }
}

function Up([string[]]$Services) {
  if (-not (Wait-Memory $NeedMB $log $Out $WaitMinutes)) { return 4 }
  & docker compose -p $project -f $compose up -d --wait @Services *>> "$Out/logs/compose.log"
  $rc = $LASTEXITCODE
  Write-Log $log "compose up $($Services -join ',') exit $rc (free now $(Get-FreeMB) MB)"
  [void](Sample-Mem "up $($Services -join ',')")
  return $rc
}

# Runs `q2post.py <args>` in a runner container, sampling memory until it exits.
function Run-Runner([string]$Tag, [string[]]$Args_) {
  $argv = @("compose", "-p", $project, "-f", $compose, "run", "--rm", "--no-deps", "-T", "--name", "$project-run", "runner") + $Args_
  $p = Start-Process -FilePath "docker" -ArgumentList $argv -NoNewWindow -PassThru `
    -RedirectStandardOutput "$Out/logs/$Tag.out.log" -RedirectStandardError "$Out/logs/$Tag.err.log"
  $null = $p.Handle
  $peak = 0.0; $minFree = [int]::MaxValue
  while (-not $p.HasExited) {
    $m = Sample-Mem $Tag
    if ($m.tot -gt $peak) { $peak = $m.tot }
    if ($m.free -lt $minFree) { $minFree = $m.free }
    $p.WaitForExit($SampleSeconds * 1000) | Out-Null
  }
  $p.WaitForExit()
  Write-Log $log "$Tag exit $($p.ExitCode); peak containers $([math]::Round($peak)) MB, min free $minFree MB"
  return $p.ExitCode
}

function Mark([string]$Step, [int]$Rc) {
  Set-Content -Path "$Out/markers/$Step.done" -Value "$Rc"
  Write-Log $log "step $Step exit $Rc"
}

$overall = 0
$pinnedUp = $false; $fixUp = $false; $touched = $false
try {
  Write-Log $log "run.ps1 pid $PID; out $Out; steps $($Steps -join ','); lanes $($Lanes -join ','); smoke $Smoke; free $(Get-FreeMB) MB"
  foreach ($s in $Steps) { Remove-Item -Force -ErrorAction SilentlyContinue "$Out/markers/$s.done" }
  foreach ($step in $Steps) {
    if (Test-Stop $Out) { Write-Log $log "STOP file found before $step"; $overall = 3; break }
    $rc = 0
    if ($step -eq "plan") {
      $pa = @("-I", $code, "plan", "--out", $Out)
      if ($Smoke) { $pa += "--smoke" }
      & $py @pa *>> "$Out/logs/plan.log"
      $rc = $LASTEXITCODE
    }
    elseif ($step -eq "report") {
      & $py -I $code report --out $Out *>> "$Out/logs/report.log"
      $rc = $LASTEXITCODE
    }
    else {
      $touched = $true
      if (-not $pinnedUp) { $rc = Up @("pinned"); $pinnedUp = ($rc -eq 0) }
      if ($rc -eq 0 -and $step -eq "replay" -and -not $fixUp) { $rc = Up @("fix"); $fixUp = ($rc -eq 0) }
      if ($rc -eq 0) {
        switch ($step) {
          "b-errors" { $rc = Run-Runner "b-errors" @("b-errors", "--work", "/work") }
          "replay" { $rc = Run-Runner "replay" @("replay", "--work", "/work") }
          "reach" {
            foreach ($l in $Lanes) {
              if (Test-Stop $Out) { $rc = 3; break }
              $x = Run-Runner "reach-lane-$l" @("reach", "--work", "/work", "--lane", "$l")
              if ($x -ne 0 -and $rc -eq 0) { $rc = $x }
            }
          }
          default { Write-Log $log "unknown step $step"; $rc = 2 }
        }
      }
    }
    Mark $step $rc
    if ($rc -ne 0 -and $overall -eq 0) { $overall = $rc }
    if ($step -eq "plan" -and $rc -ne 0) { Write-Log $log "plan failed; stopping"; break }
    if ($rc -eq 3) { break }
  }
}
catch {
  Write-Log $log "error: $_"
  if ($overall -eq 0) { $overall = 99 }
}
finally {
  if ($touched) {
    & docker compose -p $project -f $compose down -v --remove-orphans *>> "$Out/logs/compose.log"
    Write-Log $log "compose down exit $LASTEXITCODE"
  }
  Write-Log $log "run.ps1 end, exit $overall"
  Set-Content -Path "$Out/markers/q2post.done" -Value "$overall"
}
exit $overall

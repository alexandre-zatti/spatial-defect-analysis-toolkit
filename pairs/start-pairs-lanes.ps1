<#
  Starts one detached pair evaluator per lane (pairs.ps1), each in its own compose project
  (<Prefix>-l<i>, never scc-match*), with its own output folder, logs and a DONE marker holding
  the exit code. Restarting resumes (finished seeds are skipped); a stale STOP and DONE are
  removed first. Stop cleanly with stop-pairs-lanes.ps1.
  Usage: pwsh -NoLogo -NoProfile -NonInteractive -File start-pairs-lanes.ps1 -RunRoot <run>
             -OutRoot <out> -RunLabel run1 -Prefix scc-pairs-r1 [-Lanes 0,1,2,3,4]
#>
param(
    [Parameter(Mandatory)][string]$RunRoot,
    [Parameter(Mandatory)][string]$OutRoot,
    [Parameter(Mandatory)][string]$RunLabel,
    [Parameter(Mandatory)][string]$Prefix,
    [int[]]$Lanes = @(0, 1, 2, 3, 4)
)
$ErrorActionPreference = 'Stop'
if ($Prefix -match '^scc-match') { throw 'scc-match* is reserved for the matcher' }
$pwsh = (Get-Process -Id $PID).Path
$script = Join-Path $PSScriptRoot 'pairs.ps1'
New-Item -ItemType Directory -Force $OutRoot | Out-Null
foreach ($i in $Lanes) {
    $out = Join-Path $OutRoot "lane-$i"
    New-Item -ItemType Directory -Force $out | Out-Null
    Remove-Item -Force -ErrorAction SilentlyContinue "$out/STOP", "$out/DONE"
    $inner = "`$env:COMPOSE_PROJECT_NAME='$Prefix-l$i'; & '$script' -RunRoot '$RunRoot' -Out '$out' -RunLabel '$RunLabel' -Seeds 'lane-$i/*'; Set-Content -Path '$out/DONE' -Value `$LASTEXITCODE"
    $p = Start-Process -FilePath $pwsh -ArgumentList @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', $inner) `
        -RedirectStandardOutput "$out/pairs.out.log" -RedirectStandardError "$out/pairs.err.log" -WindowStyle Hidden -PassThru
    Set-Content -Path "$out/PID" -Value $p.Id
    "lane $i pair evaluator pid $($p.Id) project $Prefix-l$i out $out"
}

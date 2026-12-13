<#
  Starts one detached Q2 extractor per lane (q2.ps1), each in its own compose project
  (<ProjectPrefix>-<lane>), with its own output folder, logs and DONE marker holding the exit
  code. Mirrors ../match/start-match-lanes.ps1. After every lane's DONE holds 0, merge with
    pwsh -NoLogo -NoProfile -NonInteractive -File q2.ps1 -Command merge -Out <OutRoot> -RequireDone
  Usage: pwsh -NoLogo -NoProfile -NonInteractive -File start-q2-lanes.ps1 -RunRoot <run>
         -MatchRoot <run>-match -OutRoot <out> -RunLabel <label> [-ProjectPrefix scc-q2] [-Lanes 0,1]
#>
param(
    [Parameter(Mandatory)][string]$RunRoot,
    [Parameter(Mandatory)][string]$MatchRoot,
    [Parameter(Mandatory)][string]$OutRoot,
    [Parameter(Mandatory)][string]$RunLabel,
    [string]$ProjectPrefix = 'scc-q2',
    [int[]]$Lanes = @(0, 1, 2, 3, 4)
)
$ErrorActionPreference = 'Stop'
if ($ProjectPrefix -match '^scc-match') { throw 'project prefix scc-match* belongs to the matcher' }
$pwsh = (Get-Process -Id $PID).Path
$q2 = Join-Path $PSScriptRoot 'q2.ps1'
New-Item -ItemType Directory -Force $OutRoot | Out-Null
foreach ($i in $Lanes) {
    $done = Join-Path $MatchRoot "lane-$i/DONE"
    if (-not (Test-Path $done) -or (Get-Content $done -Raw).Trim() -ne '0') {
        "lane $i skipped: matcher DONE missing or non-zero ($done)"
        continue
    }
    $out = Join-Path $OutRoot "lane-$i"
    New-Item -ItemType Directory -Force $out | Out-Null
    Remove-Item -ErrorAction SilentlyContinue "$out/DONE"
    $inner = "`$env:COMPOSE_PROJECT_NAME='$ProjectPrefix-$i'; & '$q2' -Command extract -RunRoot '$RunRoot' -MatchRoot '$MatchRoot' -Out '$out' -RunLabel '$RunLabel' -Seeds 'lane-$i/*'; Set-Content -Path '$out/DONE' -Value `$LASTEXITCODE"
    $p = Start-Process -FilePath $pwsh -ArgumentList @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', $inner) `
        -RedirectStandardOutput "$out/q2.out.log" -RedirectStandardError "$out/q2.err.log" -WindowStyle Hidden -PassThru
    "lane $i q2 pid $($p.Id) project $ProjectPrefix-$i out $out"
}

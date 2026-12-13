<#
  Starts one detached matcher per lane (match.ps1 unchanged), each in its own compose project
  (COMPOSE_PROJECT_NAME overrides the file's project name), with its own output folder, logs and
  DONE marker holding the exit code.
  Usage: pwsh -NoLogo -NoProfile -NonInteractive -File start-match-lanes.ps1 -RunRoot <run> -OutRoot <out>
#>
param(
    [Parameter(Mandatory)][string]$RunRoot,
    [Parameter(Mandatory)][string]$OutRoot,
    [int[]]$Lanes = @(0, 1, 2, 3, 4)
)
$ErrorActionPreference = 'Stop'
$pwsh = (Get-Process -Id $PID).Path
$match = Join-Path $PSScriptRoot 'match.ps1'
New-Item -ItemType Directory -Force $OutRoot | Out-Null
foreach ($i in $Lanes) {
    $out = Join-Path $OutRoot "lane-$i"
    New-Item -ItemType Directory -Force $out | Out-Null
    $inner = "`$env:COMPOSE_PROJECT_NAME='scc-match$i'; & '$match' -Command match -RunRoot '$RunRoot' -Out '$out' -Seeds 'lane-$i/*'; Set-Content -Path '$out/DONE' -Value `$LASTEXITCODE"
    $p = Start-Process -FilePath $pwsh -ArgumentList @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', $inner) `
        -RedirectStandardOutput "$out/match.out.log" -RedirectStandardError "$out/match.err.log" -WindowStyle Hidden -PassThru
    "lane $i matcher pid $($p.Id)"
}

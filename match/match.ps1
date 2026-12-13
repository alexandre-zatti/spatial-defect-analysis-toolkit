<#
.SYNOPSIS
  Host wrapper for the matcher (PowerShell 7). Compose project scc-match, no host ports.

.EXAMPLE
  ./match.ps1 -Command match -RunRoot <run root> -Out <output folder>
  ./match.ps1 -Command control2 -Out <output folder>
  ./match.ps1 -Command unit

  -Command match     rules A and B and crash attribution on every seed
                     folder under -RunRoot (writes matches.csv, matches-summary.json,
                     matches-details.jsonl in -Out)
  -Command control2  control 2 (writes control2.csv, control2-summary.json, control2-details.json)
  -Command devseed   synthetic seed folder (-Family A or B) in -Out
  -Command unit      unit checks: EMPTY removal (pinned image) and the result-log model
  -Seeds GLOB        (match) only seed folders whose path matches GLOB
  -KeepUp            leave the three database containers running afterwards
Writes provenance.json in -Out (images, X commit, packages). Exit code: the
matcher's. For a long run, start this script detached (Start-Process) and watch -Out.
#>
param(
    [ValidateSet('match', 'control2', 'devseed', 'unit')][string]$Command = 'match',
    [string]$RunRoot,
    [string]$Out,
    [string]$Seeds,
    [ValidateSet('A', 'B')][string]$Family = 'A',
    [switch]$KeepUp
)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
if (-not $env:SCC_X_DIR) { throw 'set SCC_X_DIR to the folder that holds the tavs package' }
if (-not $env:SCC_DATA_DIR) { throw 'set SCC_DATA_DIR to the data folder mounted at /data' }
if ($RunRoot) { $env:SCC_RUN_ROOT = $RunRoot }
if ($Command -ne 'unit') {
    if (-not $Out) { throw '-Out is required' }
    New-Item -ItemType Directory -Force $Out | Out-Null
    $env:SCC_OUT_DIR = $Out
}
if ($Command -eq 'match' -and -not $RunRoot) { throw '-RunRoot is required for match' }

Push-Location $here
try {
    docker compose up -d --wait pinned before fix
    if ($LASTEXITCODE) { throw 'docker compose up failed' }
    if ($Out) {
        $prov = [ordered]@{
            started_utc  = (Get-Date).ToUniversalTime().ToString('s') + 'Z'
            command      = $Command; run_root = $RunRoot; seeds = $Seeds
            images       = [ordered]@{}
            x_commit     = (git -C $env:SCC_X_DIR rev-parse HEAD)
            x_describe   = (git -C $env:SCC_X_DIR describe --tags --always)
            x_dirty_tavs = [bool](git -C $env:SCC_X_DIR status --porcelain -- tavs)
            match_files  = [ordered]@{}
        }
        foreach ($s in 'pinned', 'before', 'fix') {
            $cid = docker compose ps -q $s
            $prov.images[$s] = docker inspect --format '{{.Config.Image}} {{.Image}}' $cid
        }
        $prov.images['matcher'] = docker image inspect --format '{{.Id}}' scc-match-runner
        Get-ChildItem "$here/scc_match/*", "$here/Dockerfile", "$here/compose.yaml" | ForEach-Object {
            $prov.match_files[$_.Name] = (Get-FileHash $_ -Algorithm SHA256).Hash
        }
        $prov | ConvertTo-Json -Depth 4 | Set-Content "$Out/provenance.json" -Encoding utf8
    }
    $run = @('compose', 'run', '--rm', '--no-deps', 'matcher', 'python', '-m')
    switch ($Command) {
        'match' {
            $a = $run + @('scc_match.match', '--run-root', '/runs', '--out', '/out', '--no-known-issue')
            if ($Seeds) { $a += @('--seeds', $Seeds) }
            docker @a
        }
        'control2' { docker @($run + @('scc_match.control2', '--out', '/out')) }
        'devseed' { docker @($run + @('scc_match.devseed', '--family', $Family, '--out', '/out')) }
        'unit' {
            docker @($run + @('scc_match.unit_remove_empty'))
            $u1 = $LASTEXITCODE
            docker @($run + @('scc_match.unit_seedio'))
            if ($u1) { $global:LASTEXITCODE = $u1 }
        }
    }
    $code = $LASTEXITCODE
}
finally {
    if (-not $KeepUp) { docker compose down -v | Out-Null }
    Pop-Location
}
exit $code

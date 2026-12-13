<#
.SYNOPSIS
  Pair evaluator, one output folder (PowerShell 7). Starts the pinned server in the compose
  project $env:COMPOSE_PROJECT_NAME (default scc-pairs), runs `eval`; if crashed pairs await the
  A replay, starts before-fix and fix and runs `replay`; always runs `report`; removes the
  containers (unless -KeepUp). Resumable: finished seeds and replayed pairs are skipped.
  A file STOP in -Out stops eval/replay cleanly between seeds (exit code 3).

.EXAMPLE
  $env:COMPOSE_PROJECT_NAME = 'scc-pairs-test'
  ./pairs.ps1 -RunRoot <run root> -Out <folder> -RunLabel run1 -Seeds 'lane-0/*'
  ./pairs.ps1 -RunRoot <run root> -Out <folder> -RunLabel q2 -PairList <pair list>.csv

  -Seeds GLOB[]   only seed folders whose 'lane-i/seed-n' path matches one of the globs
  -PairList FILE  CSV seed,table,id_a,id_b (seed: lane-i/seed-n, seed-n or n)
  -NoReplay       skip the A replay (crashed pairs stay 'pending'; rerun later without it)
  -MinFreeMB      refuse to start containers below this free physical memory (default 1024)
Exit code: eval's (0 done, 3 stopped, other = failure), else replay's; 2 = not enough memory.
#>
param(
    [Parameter(Mandatory)][string]$RunRoot,
    [Parameter(Mandatory)][string]$Out,
    [string]$RunLabel = '',
    [string[]]$Seeds,
    [string]$PairList,
    [switch]$NoReplay,
    [switch]$KeepUp,
    [int]$MinFreeMB = 1024
)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
if (-not $env:COMPOSE_PROJECT_NAME) { $env:COMPOSE_PROJECT_NAME = 'scc-pairs' }
if ($env:COMPOSE_PROJECT_NAME -match '^scc-match') { throw 'compose project scc-match* is reserved for the matcher' }
if (-not $env:SCC_X_DIR) { throw 'set SCC_X_DIR to the folder that holds the tavs package' }
$env:SCC_RUN_ROOT = $RunRoot
New-Item -ItemType Directory -Force $Out | Out-Null
$env:SCC_OUT_DIR = $Out
$listArg = @()
if ($PairList) {
    $pl = Get-Item $PairList
    $env:SCC_INPUT_DIR = $pl.DirectoryName
    $listArg = @('--pairs', "/input/$($pl.Name)")
}

function Test-Memory([string]$what) {
    $free = [int]((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024)
    Write-Host "free physical memory before ${what}: $free MB"
    if ($free -lt $MinFreeMB) { Write-Host "not enough memory (< $MinFreeMB MB); stopping"; return $false }
    return $true
}

if (-not (Test-Memory 'pinned')) { exit 2 }
$code = 0
Push-Location $here
try {
    docker compose up -d --wait pinned
    if ($LASTEXITCODE) { throw 'docker compose up pinned failed' }

    # provenance: one entry per start, appended
    $prov = [ordered]@{
        started_utc = (Get-Date).ToUniversalTime().ToString('s') + 'Z'
        project = $env:COMPOSE_PROJECT_NAME; run_root = $RunRoot; run_label = $RunLabel
        seeds = $Seeds; pair_list = $PairList
        pair_list_sha256 = $(if ($PairList) { (Get-FileHash $PairList -Algorithm SHA256).Hash })
        images = [ordered]@{
            pinned = (docker inspect --format '{{.Config.Image}} {{.Image}}' (docker compose ps -q pinned))
            before = (docker image inspect --format '{{.Id}}' tavs-geos:before-fc3eca90)
            fix = (docker image inspect --format '{{.Id}}' tavs-geos:fix-2c8e04fa)
            runner = (docker image inspect --format '{{.Id}}' scc-match-runner)
        }
        x_commit = (git -C $env:SCC_X_DIR rev-parse HEAD)
        x_describe = (git -C $env:SCC_X_DIR describe --tags --always)
        x_dirty_tavs = [bool](git -C $env:SCC_X_DIR status --porcelain -- tavs)
        code_sha256 = [ordered]@{}
    }
    $files = @(Get-ChildItem "$here/scc_pairs/*.py", "$here/compose.yaml", "$here/*.ps1") +
             @(Get-ChildItem "$here/../match/scc_match/*.py", "$here/../match/scc_match/*.sql")
    foreach ($f in $files) {
        $prov.code_sha256[(Resolve-Path -Relative $f.FullName)] = (Get-FileHash $f -Algorithm SHA256).Hash
    }
    $all = ($prov.code_sha256.Values -join '')
    $prov.code_sha256['_combined'] = [BitConverter]::ToString(
        [Security.Cryptography.SHA256]::HashData([Text.Encoding]::ASCII.GetBytes($all))).Replace('-', '')
    $pf = Join-Path $Out 'provenance.json'
    $starts = @()
    if (Test-Path $pf) { $starts = @((Get-Content $pf -Raw | ConvertFrom-Json).starts) }
    @{ starts = @($starts + $prov) } | ConvertTo-Json -Depth 6 | Set-Content $pf -Encoding utf8

    $run = @('compose', 'run', '--rm', '--no-deps', '-T', 'runner', 'python', '-m', 'scc_pairs.pairs')
    $a = $run + @('eval', '--run-root', '/runs', '--out', '/out', '--run-label', $RunLabel) + $listArg
    if ($Seeds) { $a += @('--seeds') + $Seeds }
    docker @a
    $code = $LASTEXITCODE

    $pending = 0
    $pfile = Join-Path $Out 'pending-replay.txt'
    if (Test-Path $pfile) { $pending = [int](Get-Content $pfile -Raw).Trim() }
    if ($code -eq 0 -and $pending -gt 0 -and -not $NoReplay) {
        if (-not (Test-Memory 'before/fix')) { $code = 2 }
        else {
            docker compose up -d --wait before fix
            if ($LASTEXITCODE) { throw 'docker compose up before fix failed' }
            docker @($run + @('replay', '--out', '/out'))
            $code = $LASTEXITCODE
            docker compose rm -sf before fix | Out-Null
        }
    }
    docker @($run + @('report', '--out', '/out'))
    if ($code -eq 0) { $code = $LASTEXITCODE }
}
finally {
    if (-not $KeepUp) { docker compose down -v | Out-Null }
    Pop-Location
}
exit $code

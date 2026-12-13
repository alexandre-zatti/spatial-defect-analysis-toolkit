<#
.SYNOPSIS
  Host wrapper for the Q2 case extractor (PowerShell 7). See the repository README.

  -Command extract  replay and pair extraction for the seed folders under -RunRoot (optionally
                    -Seeds GLOB), using the matcher's verdicts under -MatchRoot; writes
                    records.jsonl, cases.csv, case-pairs.csv, failures.csv, summary.json and
                    provenance.json in -Out. Starts only the pinned server, in compose project
                    $env:COMPOSE_PROJECT_NAME (default scc-q2), and removes it afterwards.
  -Command merge    dedupe across lanes: reads -Out/*/records.jsonl, writes -Out/merged/.
                    No database; runs the runner image with plain docker run.
  -MinFreeMB        extract refuses to start (exit 3) below this free physical memory.
Exit code: the extractor's (or merge's).
#>
param(
    [ValidateSet('extract', 'merge')][string]$Command = 'extract',
    [string]$RunRoot,
    [string]$MatchRoot,
    [Parameter(Mandatory)][string]$Out,
    [string]$Seeds,
    [string]$RunLabel,
    [int]$MinFreeMB = 1024,
    [switch]$RequireDone
)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
New-Item -ItemType Directory -Force $Out | Out-Null

if ($Command -eq 'merge') {
    $a = @('run', '--rm', '-e', 'PYTHONDONTWRITEBYTECODE=1', '-v', "${here}:/q2:ro", '-v', "${Out}:/data",
        '-w', '/q2', 'scc-match-runner', 'python', '-m', 'scc_q2.merge', '--in', '/data', '--out', '/data/merged')
    if ($RequireDone) { $a += '--require-done' }
    docker @a
    $code = $LASTEXITCODE
    if (-not $code) {
        $prov = [ordered]@{
            merged_utc = (Get-Date).ToUniversalTime().ToString('s') + 'Z'; lanes_root = $Out
            runner     = (docker image inspect --format '{{.Id}}' scc-match-runner)
            lane_provenance = [ordered]@{}; files = [ordered]@{}
        }
        Get-ChildItem $Out -Directory | Where-Object { Test-Path "$($_.FullName)/provenance.json" } | ForEach-Object {
            $prov.lane_provenance[$_.Name] = (Get-FileHash "$($_.FullName)/provenance.json" -Algorithm SHA256).Hash
        }
        Get-ChildItem "$here/scc_q2/*.py", "$here/q2.ps1" | ForEach-Object { $prov.files[$_.Name] = (Get-FileHash $_ -Algorithm SHA256).Hash }
        $prov | ConvertTo-Json -Depth 4 | Set-Content "$Out/merged/provenance.json" -Encoding utf8
    }
    exit $code
}

if (-not ($RunRoot -and $MatchRoot -and $RunLabel)) { throw '-RunRoot, -MatchRoot and -RunLabel are required' }
if (-not $env:COMPOSE_PROJECT_NAME) { $env:COMPOSE_PROJECT_NAME = 'scc-q2' }
if ($env:COMPOSE_PROJECT_NAME -match '^scc-match\d*$') { throw "compose project $env:COMPOSE_PROJECT_NAME belongs to the matcher" }
$freeMB = [math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024)
if ($freeMB -lt $MinFreeMB) {
    Write-Error "free physical memory $freeMB MB < $MinFreeMB MB; not starting" -ErrorAction Continue
    exit 3
}
$env:SCC_RUN_ROOT = $RunRoot
$env:SCC_MATCH_ROOT = $MatchRoot
$env:SCC_OUT_DIR = $Out

Push-Location $here
$code = 1
try {
    docker compose up -d --wait pinned
    if ($LASTEXITCODE) { throw 'docker compose up failed' }
    $prov = [ordered]@{
        started_utc   = (Get-Date).ToUniversalTime().ToString('s') + 'Z'
        compose_project = $env:COMPOSE_PROJECT_NAME
        run_label     = $RunLabel; run_root = $RunRoot; match_root = $MatchRoot; seeds = $Seeds
        free_mb_at_start = $freeMB
        images        = [ordered]@{
            pinned = (docker inspect --format '{{.Config.Image}} {{.Image}}' (docker compose ps -q pinned))
            runner = (docker image inspect --format '{{.Id}}' scc-match-runner)
        }
        matcher_done  = [ordered]@{}
        files         = [ordered]@{}
    }
    Get-ChildItem $MatchRoot -Directory | ForEach-Object {
        $d = Join-Path $_.FullName 'DONE'
        $prov.matcher_done[$_.Name] = if (Test-Path $d) { (Get-Content $d -Raw).Trim() } else { $null }
    }
    Get-ChildItem "$here/scc_q2/*.py", "$here/compose.yaml", "$here/q2.ps1", "$here/../match/scc_match/*.py" |
        ForEach-Object { $prov.files[(Resolve-Path -Relative $_.FullName)] = (Get-FileHash $_ -Algorithm SHA256).Hash }
    $prov | ConvertTo-Json -Depth 4 | Set-Content "$Out/provenance.json" -Encoding utf8
    $a = @('compose', 'run', '--rm', '--no-deps', 'q2', 'python', '-m', 'scc_q2.extract',
        '--run-root', '/runs', '--match-root', '/matchroot', '--out', '/out', '--run-label', $RunLabel)
    if ($Seeds) { $a += @('--seeds', $Seeds) }
    docker @a
    $code = $LASTEXITCODE
}
finally {
    docker compose down -v | Out-Null
    Pop-Location
}
exit $code

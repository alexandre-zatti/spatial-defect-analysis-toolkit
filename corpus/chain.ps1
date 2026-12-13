# Detached chain: waits for build_e3.done and build_spatter.done (exit code 0 each), then runs
# features and summary through run_step.ps1. Writes logs/chain.done with the first non-zero
# exit code (or 0).
$ErrorActionPreference = 'Continue'
$code = $PSScriptRoot -replace '\\', '/'
$logs = "$env:SCC_DATA_DIR/journal-2026-11-09/q1/corpus/logs"
$marker = Join-Path $logs 'chain.done'
if (Test-Path $marker) { Remove-Item $marker -Force }
$pwsh = (Get-Process -Id $PID).Path
$rc = 0
try {
    foreach ($s in 'build_e3', 'build_spatter') {
        $m = Join-Path $logs "$s.done"
        while (-not (Test-Path $m)) { Start-Sleep -Seconds 10 }
        $c = [int](Get-Content $m -Raw).Trim()
        if ($c -ne 0) { $rc = $c; throw "$s exited $c" }
    }
    foreach ($s in 'features', 'summary') {
        & $pwsh -NoLogo -NoProfile -NonInteractive -File "$code/run_step.ps1" -Step $s
        $c = [int](Get-Content (Join-Path $logs "$s.done") -Raw).Trim()
        if ($c -ne 0) { $rc = $c; throw "$s exited $c" }
    }
} catch {
    $_ | Out-String | Add-Content (Join-Path $logs 'chain.err.log')
    if ($rc -eq 0) { $rc = 97 }
} finally {
    Set-Content -Path $marker -Value "$rc"
}
exit $rc

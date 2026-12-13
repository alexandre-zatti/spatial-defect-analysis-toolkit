# Runs one corpus step (a Python script in this folder) detached-friendly: stdout and stderr to
# OUT/logs/<step>.out.log and .err.log, then OUT/logs/<step>.done holding the exit code.
# Usage: pwsh -NoLogo -NoProfile -NonInteractive -File run_step.ps1 -Step build_e3
param([Parameter(Mandatory = $true)][string]$Step)
$ErrorActionPreference = 'Continue'
$code = $PSScriptRoot -replace '\\', '/'
$out = "$env:SCC_DATA_DIR/journal-2026-11-09/q1/corpus/logs"
$py = $(if ($env:SCC_PYTHON) { $env:SCC_PYTHON } else { 'python' })
New-Item -ItemType Directory -Force $out | Out-Null
$marker = Join-Path $out "$Step.done"
if (Test-Path $marker) { Remove-Item $marker -Force }
$rc = 99
try {
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:PYTHONUTF8 = '1'
    # Start-Process writes the logs as the job runs (the & operator's redirection buffered them)
    $p = Start-Process -FilePath $py -ArgumentList @('-I', '-B', "`"$code/$Step.py`"") `
        -NoNewWindow -Wait -PassThru `
        -RedirectStandardOutput (Join-Path $out "$Step.out.log") `
        -RedirectStandardError (Join-Path $out "$Step.err.log")
    $rc = $p.ExitCode
} catch {
    $_ | Out-String | Add-Content (Join-Path $out "$Step.err.log")
    $rc = 98
} finally {
    Set-Content -Path $marker -Value "$rc"
}
exit $rc

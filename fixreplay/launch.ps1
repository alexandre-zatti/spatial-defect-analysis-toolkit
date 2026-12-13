# Fix replay launcher, meant to run detached (Start-Process). Runs fixreplay.py run and writes
# <Out>/fixreplay.done holding the exit code (0 all targets verified and ran, 3 verification
# failure, 1 exception or runner failure, 99 launcher error), also on failure.
param(
  [string]$Out = "$env:SCC_DATA_DIR/fixreplay",
  [int]$PerClass = 0,
  [string]$Targets = "",
  [string]$Inputs = "",
  [string]$Classes = ""
)
$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$py = $(if ($env:SCC_PYTHON) { $env:SCC_PYTHON } else { 'python' })
$marker = Join-Path $Out "fixreplay.done"
New-Item -ItemType Directory -Force (Join-Path $Out "logs") | Out-Null
Remove-Item -Force -ErrorAction SilentlyContinue $marker
$code = 99
try {
  $a = @("-I", (Join-Path $here "fixreplay.py"), "run", "--out", $Out)
  if ($PerClass -gt 0) { $a += @("--per-class", "$PerClass") }
  if ($Targets -ne "") { $a += @("--targets", $Targets) }
  if ($Inputs -ne "") { $a += @("--inputs", $Inputs) }
  if ($Classes -ne "") { $a += @("--classes", $Classes) }
  "$(Get-Date -Format s) launcher pid $($PID): $py $($a -join ' ')" | Add-Content (Join-Path $Out "logs/launcher.log")
  & $py @a
  $code = $LASTEXITCODE
} catch {
  "$(Get-Date -Format s) launcher error: $_" | Add-Content (Join-Path $Out "logs/launcher.log")
  $code = 99
} finally {
  "$(Get-Date -Format s) exit $code" | Add-Content (Join-Path $Out "logs/launcher.log")
  Set-Content -Path $marker -Value "$code"
}
exit $code

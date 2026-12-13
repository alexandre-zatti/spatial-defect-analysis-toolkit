<#
  Clean stop: writes STOP into each lane output folder (or into -Out for a single run). The
  evaluator finishes the seed (or replayed pair) in hand, exits with code 3, the wrapper writes
  the report and removes its containers, and DONE holds 3. Restart with the same start command
  to resume.
  Usage: pwsh -NoLogo -NoProfile -NonInteractive -File stop-pairs-lanes.ps1 -OutRoot <out> [-Lanes 0,1]
         pwsh -NoLogo -NoProfile -NonInteractive -File stop-pairs-lanes.ps1 -Out <single out folder>
#>
param(
    [string]$OutRoot,
    [string]$Out,
    [int[]]$Lanes = @(0, 1, 2, 3, 4)
)
$ErrorActionPreference = 'Stop'
$targets = if ($Out) { @($Out) } else { $Lanes | ForEach-Object { Join-Path $OutRoot "lane-$_" } }
foreach ($t in $targets) {
    if (Test-Path $t) { Set-Content -Path "$t/STOP" -Value (Get-Date -Format s); "STOP written: $t" }
}

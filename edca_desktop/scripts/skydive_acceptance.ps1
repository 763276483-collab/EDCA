<#
.SYNOPSIS
  One-click acceptance & latency benchmark runner for EDCA Skydive (M0/M1/M2/M3).
  Does NOT modify D:\EDCA_Desktop_Data or restart running production EDCA.exe.
#>
$ErrorActionPreference = "Continue"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Py = "D:\edca_v08_venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }

Write-Host "=== [M0] Rust Trimmed Executor Unit Tests (Offline) ===" -ForegroundColor Cyan
Push-Location (Join-Path $RepoRoot "skydive_executor")
try {
    & cargo test --offline
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}

Write-Host "=== [M0-M3] Python Skydive Integration, Security & 30-Run Latency Benchmark ===" -ForegroundColor Cyan
$env:PYTHONPATH = $RepoRoot
& $Py -m unittest tests.test_skydive_project -v
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "=== [Regression] Existing Desktop Assistant Tests (16/16) ===" -ForegroundColor Cyan
& $Py -m unittest tests.test_desktop_assistant -v
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "=== All EDCA-Skydive Acceptance Checks Passed ===" -ForegroundColor Green
exit 0

# Lightweight Tauri 2 shell build script (reuses local venv / separated runtime; no PyInstaller).
$ErrorActionPreference = "Stop"

$AppRoot = Split-Path -Parent $PSScriptRoot
if (-not $env:RUSTUP_HOME -and (Test-Path "D:\Tools\rustup")) { $env:RUSTUP_HOME = "D:\Tools\rustup" }
if (-not $env:CARGO_HOME -and (Test-Path "D:\Tools\cargo")) { $env:CARGO_HOME = "D:\Tools\cargo" }
if (-not $env:CARGO_TARGET_DIR -and (Test-Path "D:\Tools\cargo-target")) { $env:CARGO_TARGET_DIR = "D:\Tools\cargo-target" }
if (Test-Path "D:\Tools\cargo\bin") { $env:Path = "D:\Tools\cargo\bin;$env:Path" }

Set-Location $AppRoot
& npm.cmd run build
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Set-Location (Join-Path $AppRoot "src-tauri")
& cargo.exe build --release --locked --features tauri/custom-protocol
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$TargetDir = if ($env:CARGO_TARGET_DIR) { $env:CARGO_TARGET_DIR } else { Join-Path $AppRoot "src-tauri\target" }
$SrcExe = Join-Path $TargetDir "release\edca-desktop.exe"
$DstExe = Join-Path $AppRoot "EDCA.exe"
Copy-Item -Force $SrcExe $DstExe

$fi = Get-Item $DstExe
Write-Host "Built: $($fi.FullName) ($([math]::Round($fi.Length / 1MB, 2)) MB)"
Write-Host "SHA-256: $((Get-FileHash -Algorithm SHA256 $DstExe).Hash)"

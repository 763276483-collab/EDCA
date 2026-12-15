$ErrorActionPreference = "Stop"
.\scripts\build_sidecar.ps1
npm install
python tests\test_desktop_core.py
npm run tauri build -- --bundles nsis
$installer = Get-ChildItem -Path "src-tauri\target\release\bundle\nsis\*.exe" | Select-Object -First 1
if ($installer) { Write-Host "Installer: $($installer.FullName)"; Write-Host "SHA-256: $((Get-FileHash -Algorithm SHA256 $installer.FullName).Hash)" }

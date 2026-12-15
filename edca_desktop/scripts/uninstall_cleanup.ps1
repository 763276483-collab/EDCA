param([switch]$DeleteUserData = $false)
$ErrorActionPreference = "SilentlyContinue"
Get-Process -Name "edca-desktop","edca-bridge*" | Stop-Process -Force
Remove-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name "EDCA"
foreach ($cfg in @("$HOME\.gemini\settings.json","$HOME\.claude\settings.json","$HOME\.cursor\mcp.json","$env:APPDATA\Claude\claude_desktop_config.json","$env:APPDATA\Code\User\mcp.json")) {
    if (Test-Path $cfg) { python -c "from pathlib import Path; from core.adapters.config_patcher import rollback_config_patch; print(rollback_config_patch(Path(r'$cfg')))" }
}
if ($DeleteUserData -and (Test-Path "$env:LOCALAPPDATA\EDCA")) { Remove-Item -Recurse -Force "$env:LOCALAPPDATA\EDCA" }

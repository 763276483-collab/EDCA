<#
.SYNOPSIS
  EDCA Desktop Assistant (桌面龙龙) standalone sandbox launcher (does NOT touch production EDCA).
#>
param(
  [string]$DataDir = "",
  [ValidateSet("chat_only", "point_only", "allow_control")]
  [string]$Mode = "chat_only"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Py = "D:\edca_v08_venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }
if (-not $DataDir) {
  $DataDir = Join-Path $env:TEMP ("edca_longlong_sandbox_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
}

Write-Host "[EDCA 桌面龙龙] 使用隔离数据目录: $DataDir" -ForegroundColor Cyan
Write-Host "[EDCA 桌面龙龙] 初始模式: $Mode (不会修改正式数据库或重启正式服务)" -ForegroundColor Cyan

$env:PYTHONPATH = $RepoRoot
$code = @"
from pathlib import Path
from core.desktop_assistant.service import DesktopAssistantService
from core.desktop_assistant.overlay import DesktopLonglongOverlay

settings = {'desktop_assistant_enabled': True, 'desktop_assistant_mode': '$Mode'}
def get_s(): return dict(settings)
def upd_s(p): settings.update(p); return dict(settings)

svc = DesktopAssistantService(data_dir=Path(r'$DataDir'), get_settings=get_s, update_settings=upd_s)
try:
    ui = DesktopLonglongOverlay(svc)
    ui.run()
finally:
    svc.close()
"@
& $Py -c $code

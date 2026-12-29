<#
.SYNOPSIS
  Launch EDCA Skydive Voice Control in an isolated sandbox session (F8 Push-to-Talk, Ctrl+Alt+Esc Stop).
  Does NOT alter D:\EDCA_Desktop_Data or stop running EDCA.exe.
#>
param(
    [string]$PttHotkey = "F8",
    [switch]$ContinuousVoice,
    [switch]$ContinuousWatch,
    [switch]$OpenTestPage
)
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Py = "D:\edca_v08_venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }

if ($OpenTestPage) {
    $page = Join-Path $RepoRoot "tests\skydive_test_page.html"
    Start-Process $page
}

$env:PYTHONPATH = $RepoRoot
$cv = if ($ContinuousVoice) { "True" } else { "False" }
$cw = if ($ContinuousWatch) { "True" } else { "False" }

Write-Host "[EDCA 桌面龙龙 · Skydive] 启动独立语音操控进程（按住 $PttHotkey 说话，松开执行；Ctrl+Alt+Esc 或点顶部停止键立即中断）" -ForegroundColor Cyan
$code = @"
import time
from core.desktop_assistant.skydive_session import SkydiveSessionService

svc = SkydiveSessionService(sim_mode=False, use_named_pipe=True)
res = svc.start_session(
    ptt_hotkey='$PttHotkey',
    continuous_voice=$cv,
    continuous_watch=$cw,
    start_mic=True,
)
print('Session status:', res.get('ok'), 'hotkey_conflict:', res.get('hotkey_conflict'), 'asr:', res.get('asr', {}).get('available'))
try:
    while svc.get_status().get('active'):
        time.sleep(0.5)
except KeyboardInterrupt:
    pass
finally:
    svc.close()
    print('EDCA Skydive exited cleanly.')
"@
& $Py -c $code

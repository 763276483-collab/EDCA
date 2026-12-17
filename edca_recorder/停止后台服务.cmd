@echo off
chcp 65001 >nul
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'node.exe' -and $_.CommandLine -like '*EDCA_Recorder*server.cjs*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host ('已停止 EDCA Recorder 进程 PID=' + $_.ProcessId) }"
echo 后台服务已停止。
pause

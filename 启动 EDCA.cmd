@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0edca_desktop\scripts\start_edca_desktop.ps1" %*
if errorlevel 1 (
  pause
  exit /b 1
)

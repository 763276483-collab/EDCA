@echo off
setlocal
set "PYTHONPATH="
set "PYTHONUTF8=1"
set "PYTHONNOUSERSITE=1"
set "PYTHONDONTWRITEBYTECODE=1"
"%~dp0runtime\python.exe" "%~dp0edca_desktop\scripts\local_control.py" stop
if errorlevel 1 (
  pause
  exit /b 1
)

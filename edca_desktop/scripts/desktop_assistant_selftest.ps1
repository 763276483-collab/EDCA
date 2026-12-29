<#
.SYNOPSIS
  One-click Windows self-test for EDCA Desktop Assistant (桌面龙龙) in isolated sandbox.
  Does NOT deploy, restart production EDCA, or modify D:\EDCA_Desktop_Data.
#>
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$Py = "D:\edca_v08_venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }

Write-Host "=== 1. Hardware & CLI Snapshot ===" -ForegroundColor Cyan
Get-CimInstance Win32_OperatingSystem | Select-Object Caption, Version, OSArchitecture, TotalVisibleMemorySize, FreePhysicalMemory | Format-List
Get-CimInstance Win32_Processor | Select-Object Name, NumberOfLogicalProcessors | Format-List
Get-CimInstance Win32_Battery | Select-Object BatteryStatus, EstimatedChargeRemaining | Format-List
Get-Command codex, deskdive -ErrorAction SilentlyContinue | Select-Object Name, Source | Format-Table -AutoSize

Write-Host "=== 2. Desktop Assistant Unit & Contract Tests (Isolated Sandbox) ===" -ForegroundColor Cyan
& $Py -m unittest tests.test_desktop_assistant -v

Write-Host "=== 3. Existing Core & Remote MCP Regression Tests ===" -ForegroundColor Cyan
& $Py -m unittest tests.test_antigravity_mcp_and_hooks tests.test_remote_mcp_chatgpt -v

Write-Host "=== Self-Test Complete ===" -ForegroundColor Green

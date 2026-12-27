param(
  [int]$Port = 47821,
  [string]$DataDir = "",
  [string]$PythonExe = "D:\edca_v08_venv\Scripts\python.exe",
  [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$AppRoot = Split-Path -Parent $PSScriptRoot
if (-not $DataDir) {
  if ($env:EDCA_DATA_DIR) {
    $DataDir = $env:EDCA_DATA_DIR
  } elseif (Test-Path "D:\") {
    $DataDir = "D:\EDCA_Desktop_Data"
  } else {
    $DataDir = Join-Path $env:LOCALAPPDATA "EDCA_Desktop_Data"
  }
}
if (-not (Test-Path $PythonExe)) {
  $localVenv = Join-Path $AppRoot ".venv\Scripts\python.exe"
  if (Test-Path $localVenv) {
    $PythonExe = $localVenv
  } else {
    $PythonExe = (Get-Command python -ErrorAction Stop).Source
  }
}
$PythonwExe = Join-Path (Split-Path -Parent $PythonExe) "pythonw.exe"
$DaemonExe = if (Test-Path $PythonwExe) { $PythonwExe } else { $PythonExe }

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
$env:EDCA_DATA_DIR = $DataDir
$env:PPNLP_HOME = Join-Path $DataDir "paddlenlp_cache"

# Check if already running on target port
$epFile = Join-Path $DataDir "runtime_endpoint.json"
$alreadyUp = $false
if (Test-Path $epFile) {
  try {
    $ep = Get-Content $epFile -Raw | ConvertFrom-Json
    $proc = Get-Process -Id $ep.pid -ErrorAction SilentlyContinue
    if ($proc) {
      $Port = [int]$ep.port
      $alreadyUp = $true
    }
  } catch {}
}

if (-not $alreadyUp) {
  $logDir = Join-Path $DataDir "logs"
  New-Item -ItemType Directory -Force -Path $logDir | Out-Null
  Start-Process -FilePath $DaemonExe `
    -ArgumentList @("-m", "core.daemon", "--port", "$Port", "--data-dir", $DataDir) `
    -WorkingDirectory $AppRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $logDir "daemon_stdout.log") `
    -RedirectStandardError (Join-Path $logDir "daemon_stderr.log")

  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 300
    if (Test-Path $epFile) {
      try {
        $ep = Get-Content $epFile -Raw | ConvertFrom-Json
        if ($ep.port) { $Port = [int]$ep.port; break }
      } catch {}
    }
  }
}

$url = "http://127.0.0.1:$Port/"
Write-Host "EDCA Desktop v0.9 running at $url (data: $DataDir)"

if (-not $NoBrowser) {
  # Use the native shell for an EDCA-themed caption and native window controls.
  $shellPath = Join-Path $AppRoot "EDCA.exe"
  if (Test-Path -LiteralPath $shellPath -PathType Leaf) {
    try {
      Start-Process -FilePath $shellPath -WorkingDirectory $AppRoot -ErrorAction Stop
      return
    } catch {
      Write-Warning "Could not launch EDCA.exe. Opening the web interface."
    }
  }
  $edge = "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
  if (-not (Test-Path $edge)) { $edge = "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe" }
  if (Test-Path $edge) {
    Start-Process -FilePath $edge -ArgumentList @("--app=$url")
  } else {
    Start-Process $url
  }
}

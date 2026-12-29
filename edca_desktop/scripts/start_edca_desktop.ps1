param(
  [int]$Port = 47821,
  [string]$DataDir = "",
  [string]$PythonExe = "",
  [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$AppRoot = Split-Path -Parent $PSScriptRoot
if (-not $DataDir) {
  if ($env:EDCA_DATA_DIR) {
    $DataDir = $env:EDCA_DATA_DIR
  } else {
    $DataDir = Join-Path $env:LOCALAPPDATA "EDCA"
  }
}
if (-not $PythonExe) {
  $PythonExe = Join-Path (Split-Path -Parent $AppRoot) ".venv\Scripts\python.exe"
  $portable = Join-Path (Split-Path -Parent $AppRoot) "runtime\python.exe"
  if (Test-Path -LiteralPath $portable -PathType Leaf) {
    $PythonExe = $portable
    # Avoid creating thousands of bytecode files on the first launch of the
    # unpacked ML packages. Keep the installed development environment unchanged.
    $env:PYTHONDONTWRITEBYTECODE = "1"
  }
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
  throw "Missing EDCA Python environment: $PythonExe"
}

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
$env:EDCA_DATA_DIR = $DataDir
$env:PPNLP_HOME = Join-Path $DataDir "paddlenlp_cache"
$env:HF_HOME = Join-Path $DataDir "huggingface_cache"
$env:MPLCONFIGDIR = Join-Path $DataDir "matplotlib_cache"
$env:HF_HUB_OFFLINE = "1"
$env:EDCA_MODEL_MODE = "on_demand"
$env:PYTHONPATH = ""
$env:HF_HUB_DISABLE_TELEMETRY = "1"
$env:PYTHONUTF8 = "1"
$env:PYTHONNOUSERSITE = "1"
$env:OMP_NUM_THREADS = "1"

# Check if already running on target port
$epFile = Join-Path $DataDir "runtime_endpoint.json"
$alreadyUp = $false
if (Test-Path $epFile) {
  try {
    $ep = Get-Content $epFile -Raw | ConvertFrom-Json
    $proc = Get-Process -Id $ep.pid -ErrorAction SilentlyContinue
    if ($proc -and $proc.ProcessName -in @("python","pythonw") -and $ep.host -eq "127.0.0.1") {
      $Port = [int]$ep.port
      $alreadyUp = $true
    }
  } catch {}
}

if (-not $alreadyUp) {
  $oldEndpointTime = [IO.File]::GetLastWriteTimeUtc($epFile)
  $logDir = Join-Path $DataDir "logs"
  New-Item -ItemType Directory -Force -Path $logDir | Out-Null
  $daemon = Start-Process -FilePath $PythonExe -PassThru `
    -ArgumentList @("-m", "core.daemon", "--port", "$Port") `
    -WorkingDirectory $AppRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $logDir "daemon_stdout.log") `
    -RedirectStandardError (Join-Path $logDir "daemon_stderr.log")

  for ($i = 0; $i -lt 100; $i++) {
    Start-Sleep -Milliseconds 300
    if ($daemon.HasExited) { throw "EDCA startup failed. See $logDir\daemon_stderr.log" }
    if ((Test-Path $epFile) -and [IO.File]::GetLastWriteTimeUtc($epFile) -ne $oldEndpointTime) {
      try {
        $ep = Get-Content $epFile -Raw | ConvertFrom-Json
        if ($ep.port -and $ep.host -eq "127.0.0.1") { $Port = [int]$ep.port; break }
      } catch {}
    }
  }
}

& $PythonExe (Join-Path $PSScriptRoot "local_control.py") check $Port
if ($LASTEXITCODE -ne 0) { throw "EDCA did not respond to the health check." }
$url = "http://127.0.0.1:$Port/"
Write-Host "EDCA Desktop running at $url (data: $DataDir)"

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

param(
    [switch]$Tidy,
    [string]$Output = "dist\edca-link.exe"
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Push-Location $scriptDir
try {
    $goCmd = Get-Command go -ErrorAction SilentlyContinue
    if (-not $goCmd) {
        Write-Error "Go toolchain not found on PATH. Install Go 1.24+ (https://go.dev/dl/) and re-run this script."
        exit 1
    }

    Write-Host "Go version: $(& go version)"

    if ($Tidy -or -not (Test-Path "go.sum")) {
        Write-Host "Running go mod tidy..."
        & go mod tidy
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    Write-Host "Running unit tests..."
    & go test -v ./...
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $outPath = Join-Path $scriptDir $Output
    $outDir = Split-Path -Parent $outPath
    if (-not (Test-Path $outDir)) {
        New-Item -ItemType Directory -Path $outDir -Force | Out-Null
    }

    Write-Host "Building $outPath ..."
    $env:GOOS = "windows"
    $env:GOARCH = "amd64"
    $env:CGO_ENABLED = "0"
    & go build -trimpath -ldflags="-s -w" -o $outPath .
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "Build succeeded: $outPath"
}
finally {
    Pop-Location
}

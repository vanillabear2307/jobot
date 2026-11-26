<#
.SYNOPSIS
    Starts the JobBot FastAPI daemon bound strictly to 127.0.0.1:8000.
#>
[CmdletBinding()]
param(
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$DaemonDir = Join-Path $RepoRoot "daemon"
$VenvPython = Join-Path $DaemonDir ".venv\Scripts\python.exe"
$EnvFile = Join-Path $DaemonDir ".env"

if (-not (Test-Path $VenvPython)) {
    Write-Error "Virtual environment not found at $VenvPython. Create it and install daemon\requirements.txt first."
}

if (-not (Test-Path $EnvFile)) {
    Write-Warning "No .env file found at $EnvFile. Copy daemon\.env.example to daemon\.env and fill in your tokens/secrets."
}

$VenvScripts = Join-Path $DaemonDir ".venv\Scripts"
$env:Path = "$VenvScripts;$env:Path"

Push-Location $DaemonDir
try {
    & $VenvPython -m uvicorn app.main:app --host 127.0.0.1 --port $Port
}
finally {
    Pop-Location
}

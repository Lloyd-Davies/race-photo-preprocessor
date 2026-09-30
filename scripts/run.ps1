param([switch]$Local)
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
Push-Location $repoRoot
try {
    $devPython = Join-Path $repoRoot '.venv-dev/Scripts/python.exe'
    if (!(Test-Path $devPython)) { throw 'Run scripts/setup.ps1 first. No other repo environment is used.' }
    if ($Local) { & $devPython scripts/run-local.py }
    else { & $devPython -m preprocessor.app }
    if ($LASTEXITCODE -ne 0) { throw 'Desktop app exited with an error.' }
} finally { Pop-Location }

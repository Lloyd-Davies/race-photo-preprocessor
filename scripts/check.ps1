$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
$previousQt = $env:QT_QPA_PLATFORM
Push-Location $repoRoot
try {
    $devPython = Join-Path $repoRoot '.venv-dev/Scripts/python.exe'
    if (!(Test-Path $devPython)) { throw 'Run scripts/setup.ps1 first.' }
    $env:QT_QPA_PLATFORM = 'offscreen'
    & $devPython -m pytest tests -q --tb=short -p no:faulthandler
    if ($LASTEXITCODE -ne 0) { throw 'Desktop tests failed.' }
} finally { $env:QT_QPA_PLATFORM = $previousQt; Pop-Location }

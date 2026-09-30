param([string]$PythonExe = '')
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
Push-Location $repoRoot
try {
    if (!(Test-Path '.venv-dev/Scripts/python.exe')) {
        if ($PythonExe) { & $PythonExe -c 'import sys; assert sys.version_info[:2] == (3,11), "Python 3.11 required"'; if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 required' }; & $PythonExe -m venv .venv-dev }
        else { & py -3.11 -m venv .venv-dev }
        if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.11 or pass -PythonExe with its absolute path.' }
    }
    $devPython = Join-Path $repoRoot '.venv-dev/Scripts/python.exe'
    & $devPython -c 'import sys; assert sys.version_info[:2] == (3,11), "Python 3.11 required"'
    if ($LASTEXITCODE -ne 0) { throw 'Existing .venv-dev must use Python 3.11.' }
    & $devPython -m pip install -e '.[dev]'
    if ($LASTEXITCODE -ne 0) { throw 'Desktop dependency installation failed.' }
} finally { Pop-Location }

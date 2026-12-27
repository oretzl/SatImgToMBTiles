# Start script for satimg2mbtiles.py
# Creates/updates a local Python venv (.venv) and runs the converter inside it.
# All arguments are passed through, e.g.:  .\run.ps1 --src-crs EPSG:31255 --maxzoom 19

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$venvDir    = Join-Path $PSScriptRoot '.venv'
$venvPython = Join-Path $venvDir 'Scripts\python.exe'
$reqFile    = Join-Path $PSScriptRoot 'requirements.txt'
$marker     = Join-Path $venvDir '.installed'

function Find-BasePython {
    # rasterio ships wheels for released Python versions first, so prefer 3.14 / 3.13 / 3.12.
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($ver in @('3.14', '3.13', '3.12', '3.15')) {
            & py "-$ver" -c "import sys" 2>$null
            if ($LASTEXITCODE -eq 0) { return @('py', "-$ver") }
        }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) { return @('python') }
    throw 'No Python installation found. Install Python 3.12+ from https://www.python.org/'
}

if (-not (Test-Path -LiteralPath $venvPython)) {
    $base = Find-BasePython
    Write-Host "Creating virtual environment with: $($base -join ' ')"
    $exe = $base[0]
    $baseArgs = @()
    if ($base.Count -gt 1) { $baseArgs = $base[1..($base.Count - 1)] }
    & $exe @baseArgs -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw 'Creating the virtual environment failed.' }
}

$needInstall = -not (Test-Path -LiteralPath $marker)
if (-not $needInstall) {
    $needInstall = (Get-Item -LiteralPath $reqFile).LastWriteTime -gt (Get-Item -LiteralPath $marker).LastWriteTime
}
if ($needInstall) {
    Write-Host 'Installing dependencies into .venv ...'
    & $venvPython -m pip install --upgrade pip --quiet
    if ($LASTEXITCODE -ne 0) { throw 'pip upgrade failed.' }
    & $venvPython -m pip install -r $reqFile
    if ($LASTEXITCODE -ne 0) { throw 'Installing requirements failed.' }
    Set-Content -LiteralPath $marker -Value (Get-Date -Format o) -Encoding utf8
}

# Python reports errors on stderr; don't let PowerShell 5.1 turn that into a terminating error.
$ErrorActionPreference = 'Continue'
& $venvPython (Join-Path $PSScriptRoot 'satimg2mbtiles.py') @args
exit $LASTEXITCODE

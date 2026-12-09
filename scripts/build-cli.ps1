$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
$python = if ($env:CLOUD_STORAGE_PYTHON) {
    (Resolve-Path -LiteralPath $env:CLOUD_STORAGE_PYTHON).Path
} elseif (Test-Path -LiteralPath $venvPython) {
    $venvPython
} else {
    (Get-Command python -ErrorAction Stop).Source
}
$distRoot = if ($env:CLOUD_STORAGE_BUILD_DIST) { $env:CLOUD_STORAGE_BUILD_DIST } else { Join-Path $projectRoot 'dist' }
$workRoot = if ($env:CLOUD_STORAGE_BUILD_WORK) { $env:CLOUD_STORAGE_BUILD_WORK } else { Join-Path $projectRoot 'build' }
& $python (Join-Path $projectRoot 'scripts\package-app.py') --noconfirm --clean --distpath $distRoot --workpath $workRoot (Join-Path $projectRoot 'packaging\CloudStorageCLI.spec')
if ($LASTEXITCODE -ne 0) { throw 'CLI build failed' }

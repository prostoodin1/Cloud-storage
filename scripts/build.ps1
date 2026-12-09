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
$env:CLOUD_STORAGE_PYTHON = $python

& $python -m pytest
if ($LASTEXITCODE -ne 0) { throw 'Tests failed.' }
& $python (Join-Path $projectRoot 'scripts\generate_icon.py')
if ($LASTEXITCODE -ne 0) { throw 'Icon generation failed.' }
& $python (Join-Path $PSScriptRoot 'package-app.py') --noconfirm --clean --distpath $distRoot --workpath $workRoot (Join-Path $projectRoot 'packaging\CloudStorageServer.spec')
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed.' }
& $python (Join-Path $PSScriptRoot 'package-app.py') --noconfirm --clean --distpath $distRoot --workpath $workRoot (Join-Path $projectRoot 'packaging\CloudStorageContainerManager.spec')
if ($LASTEXITCODE -ne 0) { throw 'Container Manager build failed.' }
& $python (Join-Path $PSScriptRoot 'package-app.py') --noconfirm --clean --distpath $distRoot --workpath $workRoot (Join-Path $projectRoot 'packaging\CloudStorageLegacyCore.spec')
if ($LASTEXITCODE -ne 0) { throw 'Compatibility Core build failed.' }
& (Join-Path $PSScriptRoot 'build-core-go.ps1')
if ($LASTEXITCODE -ne 0) { throw 'Native Go Core build failed.' }
& $python (Join-Path $PSScriptRoot 'package-app.py') --noconfirm --clean --distpath $distRoot --workpath $workRoot (Join-Path $projectRoot 'packaging\CloudStorageClient.spec')
if ($LASTEXITCODE -ne 0) { throw 'Desktop Client build failed.' }

& (Join-Path $PSScriptRoot 'build-cli.ps1')
if ($LASTEXITCODE -ne 0) { throw 'CLI build failed.' }
Write-Host "Build ready: $distRoot"

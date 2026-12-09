param([switch]$UseExistingBuild)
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
$version = (& $python -c "from cloud_storage import __version__; print(__version__)").Trim()
$releaseRoot = Join-Path $projectRoot "work\release-$version"
$env:CLOUD_STORAGE_PYTHON = $python
$env:CLOUD_STORAGE_BUILD_DIST = if ($UseExistingBuild) {
    if ($env:CLOUD_STORAGE_BUILD_DIST) { $env:CLOUD_STORAGE_BUILD_DIST } else { Join-Path $projectRoot 'dist' }
} else { Join-Path $releaseRoot 'dist' }
$env:CLOUD_STORAGE_BUILD_WORK = Join-Path $releaseRoot 'build'
$compilerCandidates = @(
    $env:CLOUD_STORAGE_ISCC,
    (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
    (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe'),
    (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe')
)
$compiler = $compilerCandidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
if (-not $compiler) {
    throw 'Inno Setup 6 was not found. Install it and run the build again.'
}

if ($UseExistingBuild) {
    foreach ($component in @('CloudStorageServerManager','CloudStorageContainerManager','CloudStorageServerCore','CloudStorageLegacyCore','CloudStorageServerService','CloudStorageClient')) {
        $executable = Join-Path $env:CLOUD_STORAGE_BUILD_DIST "$component\$component.exe"
        if (-not (Test-Path -LiteralPath $executable)) { throw "Build the applications before packaging: $executable" }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageCLI.exe'))) { throw 'Build the CLI before packaging.' }
} else {
    & (Join-Path $PSScriptRoot 'build.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'Application build failed.' }
}
& (Join-Path $PSScriptRoot 'build-drive.ps1')
if ($LASTEXITCODE -ne 0) { throw 'Drive build failed.' }
& (Join-Path $PSScriptRoot 'fetch-packaging-deps.ps1')
if ($LASTEXITCODE -ne 0) { throw 'Packaging dependency download failed.' }

$signScript = Join-Path $PSScriptRoot 'sign-windows-files.ps1'
$applicationBinaries = @(
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageServerManager\CloudStorageServerManager.exe'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageContainerManager\CloudStorageContainerManager.exe'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageServerCore\CloudStorageServerCore.exe'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageLegacyCore\CloudStorageLegacyCore.exe'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageServerService\CloudStorageServerService.exe'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageClient\CloudStorageClient.exe'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageClient\CloudStorageDrive.exe')
)
& $signScript -Paths $applicationBinaries

& $compiler (Join-Path $projectRoot 'packaging\CloudStorageClient.iss')
if ($LASTEXITCODE -ne 0) { throw 'Client installer build failed.' }
& $compiler (Join-Path $projectRoot 'packaging\CloudStorageServer.iss')
if ($LASTEXITCODE -ne 0) { throw 'Server installer build failed.' }
$outputs = Join-Path $projectRoot 'outputs'
$versionedSetups = @(
    (Join-Path $outputs "CloudStorage-Client-Setup-$version-windows-x64.exe"),
    (Join-Path $outputs "CloudStorage-Server-Setup-$version-windows-x64.exe")
)
& $signScript -Paths $versionedSetups
$bootstrapDist = Join-Path $releaseRoot 'installer-dist'
$bootstrapWork = Join-Path $releaseRoot 'installer-build'
$bootstrapSpec = Join-Path $releaseRoot 'installer-spec'
New-Item -ItemType Directory -Path $bootstrapDist, $bootstrapWork, $bootstrapSpec -Force | Out-Null
& $python (Join-Path $PSScriptRoot 'package-app.py') --noconfirm --clean --onefile --windowed `
    --name 'CloudStorage-Client-Installer-windows-x64' `
    --icon (Join-Path $projectRoot 'assets\cloud-storage.ico') `
    --distpath $bootstrapDist --workpath (Join-Path $bootstrapWork 'client') `
    --specpath $bootstrapSpec `
    (Join-Path $projectRoot 'cloud_storage\installer\client_main.py')
if ($LASTEXITCODE -ne 0) { throw 'Stable client installer build failed.' }
& $python (Join-Path $PSScriptRoot 'package-app.py') --noconfirm --clean --onefile --windowed `
    --name 'CloudStorage-Server-Installer-windows-x64' `
    --icon (Join-Path $projectRoot 'assets\cloud-storage.ico') `
    --distpath $bootstrapDist --workpath (Join-Path $bootstrapWork 'server') `
    --specpath $bootstrapSpec `
    (Join-Path $projectRoot 'cloud_storage\installer\server_main.py')
if ($LASTEXITCODE -ne 0) { throw 'Stable server installer build failed.' }
Copy-Item -LiteralPath (Join-Path $bootstrapDist 'CloudStorage-Client-Installer-windows-x64.exe') -Destination $outputs -Force
Copy-Item -LiteralPath (Join-Path $bootstrapDist 'CloudStorage-Server-Installer-windows-x64.exe') -Destination $outputs -Force
$bootstrapInstallers = @(
    (Join-Path $outputs 'CloudStorage-Client-Installer-windows-x64.exe'),
    (Join-Path $outputs 'CloudStorage-Server-Installer-windows-x64.exe')
)
& $signScript -Paths $bootstrapInstallers
$clientZip = Join-Path $outputs "CloudStorage-Desktop-Client-$version-windows-x64.zip"
$serverZip = Join-Path $outputs "CloudStorage-Server-Manager-$version-windows-x64.zip"
Compress-Archive -Path (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageClient') -DestinationPath $clientZip -CompressionLevel Optimal -Force
Compress-Archive -Path @(
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageServerManager'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageContainerManager'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageServerCore'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageLegacyCore'),
    (Join-Path $env:CLOUD_STORAGE_BUILD_DIST 'CloudStorageServerService')
) -DestinationPath $serverZip -CompressionLevel Optimal -Force
Write-Host "Stable online installers and versioned setup payloads ready in $projectRoot\outputs"

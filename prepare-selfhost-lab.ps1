param([string]$Distro = 'CloudStorageBeta8Lab')
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Сначала установите зависимости проекта и подготовьте Network Lab.' }
Push-Location $PSScriptRoot
try {
    & $python -m fresh_storage.netlab.prepare_selfhost --distro $Distro
    $resultCode = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $resultCode

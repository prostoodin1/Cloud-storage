param([int]$Port = 9030)
$ErrorActionPreference = 'Stop'
if ($Port -lt 1024 -or $Port -gt 65535) { throw 'Выберите порт от 1024 до 65535' }
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Сначала установите зависимости проекта по README.md' }
Write-Host "Network Lab: http://127.0.0.1:$Port — остановка Ctrl+C"
Push-Location $PSScriptRoot
try {
    & $python -m fresh_storage.netlab --port $Port
    $resultCode = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $resultCode

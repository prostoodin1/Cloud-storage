param([string]$InnoCompiler, [switch]$SkipBundle)
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $python)) { throw 'Установите зависимости проекта и extra [build].' }
    $version = (& $python -c 'from fresh_storage import __version__; print(__version__)').Trim()
    if ($LASTEXITCODE -ne 0) { throw 'Не удалось определить версию.' }
    if (-not $InnoCompiler) { $InnoCompiler = (Get-Command ISCC.exe -ErrorAction Stop).Source }
    if (-not $SkipBundle) {
        & $python -m PyInstaller --noconfirm --clean --console --onedir --name CloudStorage --collect-data fresh_storage --collect-data textual --copy-metadata textual --copy-metadata rich --hidden-import win32timezone --distpath dist --workpath build/frozen --specpath build packaging/fresh-entry.py
        if ($LASTEXITCODE -ne 0) { throw 'Сборка программы завершилась ошибкой.' }
    }
    $bundle = Join-Path $PSScriptRoot 'dist/CloudStorage'
    $zrokBinary = Join-Path $PSScriptRoot '.tools/zrok2/2.0.12/zrok2.exe'
    if (-not (Test-Path -LiteralPath $zrokBinary)) { throw 'Подготовьте проверенный zrok2 в .tools/zrok2/2.0.12/zrok2.exe.' }
    $actual = (Get-FileHash -LiteralPath $zrokBinary -Algorithm SHA256).Hash.ToLowerInvariant()
    $expected = (& $python -c 'from fresh_storage.zrok import BINARY_SHA; print(BINARY_SHA)').Trim()
    if ($actual -ne $expected) { throw 'Контрольная сумма zrok2 не совпадает.' }
    & $InnoCompiler "/DAppVersion=$version" "/DBundleDir=$bundle" "/DZrokBinary=$zrokBinary" packaging/CloudStorageFresh.iss
    if ($LASTEXITCODE -ne 0) { throw 'Сборка установщика завершилась ошибкой.' }
    Get-FileHash -LiteralPath (Join-Path $PSScriptRoot "dist/CloudStorage-Setup-$version.exe") -Algorithm SHA256
} finally {
    Pop-Location
}

param([string]$InnoCompiler, [switch]$SkipBundle, [string]$OutputDirectory = "dist")
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $python)) { throw 'Установите зависимости проекта и extra [build].' }
    $version = (& $python -c 'from fresh_storage import __version__; print(__version__)').Trim()
    if ($LASTEXITCODE -ne 0) { throw 'Не удалось определить версию.' }
    if (-not $InnoCompiler) { $InnoCompiler = (Get-Command ISCC.exe -ErrorAction Stop).Source }
    $outputRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot $OutputDirectory))
    if (-not $outputRoot.StartsWith($PSScriptRoot.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Каталог сборки должен находиться внутри проекта.' }
    if (-not $SkipBundle) {
        & $python -m PyInstaller --noconfirm --clean --console --onedir --name CloudStorage --collect-data fresh_storage --collect-data textual --copy-metadata textual --copy-metadata rich --hidden-import win32timezone --hidden-import textual.widgets._tab_pane --hidden-import textual.widgets._select --hidden-import textual.widgets._collapsible --distpath $outputRoot --workpath build/frozen --specpath build packaging/fresh-entry.py
        if ($LASTEXITCODE -ne 0) { throw 'Сборка программы завершилась ошибкой.' }
    }
    $bundle = Join-Path $outputRoot 'CloudStorage'
    & (Join-Path $bundle 'CloudStorage.exe') --check-interface
    if ($LASTEXITCODE -ne 0) { throw 'Проверка интерфейса готового EXE не прошла; установщик не создаётся.' }
    @{ format = 1; version = $version } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $PSScriptRoot 'build/current.json') -Encoding UTF8
    $zrokBinary = Join-Path $PSScriptRoot '.tools/zrok2/2.0.12/zrok2.exe'
    if (-not (Test-Path -LiteralPath $zrokBinary)) { throw 'Подготовьте проверенный zrok2 в .tools/zrok2/2.0.12/zrok2.exe.' }
    $actual = (Get-FileHash -LiteralPath $zrokBinary -Algorithm SHA256).Hash.ToLowerInvariant()
    $expected = (& $python -c 'from fresh_storage.zrok import BINARY_SHA; print(BINARY_SHA)').Trim()
    if ($actual -ne $expected) { throw 'Контрольная сумма zrok2 не совпадает.' }
    $componentDirectory = Join-Path $bundle 'components'
    New-Item -ItemType Directory -Path $componentDirectory -Force | Out-Null
    Copy-Item -LiteralPath $zrokBinary -Destination (Join-Path $componentDirectory 'zrok2.exe')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'fresh_storage/zrok-LICENSE.txt') -Destination (Join-Path $componentDirectory 'zrok-LICENSE.txt')
    & $python -c 'import sys,zipfile; from pathlib import Path; root=Path(sys.argv[1]); out=Path(sys.argv[2]); z=zipfile.ZipFile(out,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=3); [z.write(p,p.relative_to(root).as_posix()) for p in sorted(root.rglob("*")) if p.is_file()]; z.close()' $bundle (Join-Path $outputRoot "CloudStorage-Update-$version-windows-x64.zip")
    if ($LASTEXITCODE -ne 0) { throw 'Сборка пакета обновления завершилась ошибкой.' }
    & $InnoCompiler "/O$outputRoot" "/DAppVersion=$version" "/DBundleDir=$bundle" "/DZrokBinary=$zrokBinary" packaging/CloudStorageFresh.iss
    if ($LASTEXITCODE -ne 0) { throw 'Сборка установщика завершилась ошибкой.' }
    Get-FileHash -LiteralPath (Join-Path $outputRoot "CloudStorage-Setup-$version.exe") -Algorithm SHA256
} finally {
    Pop-Location
}

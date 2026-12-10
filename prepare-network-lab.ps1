param([Parameter(Mandatory=$true)][string]$Distro)
$ErrorActionPreference = 'Stop'
$sourcePath = $PSScriptRoot.Replace('\','/')
$linuxSource = (& wsl.exe -d $Distro --exec wslpath -a -u $sourcePath | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Не удалось открыть папку проекта в выбранной WSL-среде' }
& wsl.exe -d $Distro -u root --exec sh -lc 'command -v python3 && command -v ip && command -v iptables && command -v tc && command -v unshare && command -v mount'
if ($LASTEXITCODE -ne 0) { throw 'В Linux нужны python3, venv, iproute2 (включая tc), iptables и unshare' }
& wsl.exe -d $Distro -u root --exec python3 -m venv /opt/cloud-storage-network-lab/venv
if ($LASTEXITCODE -ne 0) { throw 'Не удалось создать отдельное окружение стенда' }
$packagePath = $linuxSource + '[lab]'
& wsl.exe -d $Distro -u root --exec /opt/cloud-storage-network-lab/venv/bin/python -m pip install $packagePath --disable-pip-version-check
if ($LASTEXITCODE -ne 0) { throw 'Не удалось установить зависимости стенда' }
Write-Host 'Готово. Запуск: ./network-lab.ps1, затем http://127.0.0.1:9030'

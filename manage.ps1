param([string]$Config = (Join-Path $PSScriptRoot 'server.json'), [string]$MailConfig, [switch]$Zrok)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Сначала установите зависимости по инструкции README.md' }
$arguments = @('-m', 'fresh_storage', '--tui', '--config', $Config)
if ($Zrok) { $arguments = @('-m', 'fresh_storage', '--setup-zrok', '--config', $Config) }
if ($MailConfig) { $arguments += @('--mail-config', $MailConfig) }
& $python @arguments
exit $LASTEXITCODE

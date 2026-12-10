param([string]$Config = (Join-Path $PSScriptRoot 'server.json'), [string]$MailConfig)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Сначала установите зависимости по инструкции README.md' }
$arguments = @('-m', 'fresh_storage', '--configure', '--config', $Config)
if ($MailConfig) { $arguments += @('--mail-config', $MailConfig) }
& $python @arguments
exit $LASTEXITCODE

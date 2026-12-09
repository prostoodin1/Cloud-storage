param(
    [string]$MailConfig,
    [string]$Directory = (Join-Path $PSScriptRoot 'data'),
    [string]$ListenAddress = '127.0.0.1',
    [int]$Port = 8800,
    [string]$PublicUrl = 'http://127.0.0.1:8800'
)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Сначала установите зависимости по инструкции README.md'
}
$arguments = @('-m', 'fresh_storage', '--directory', $Directory, '--host', $ListenAddress, '--port', "$Port", '--public-url', $PublicUrl)
if ($MailConfig) { $arguments += @('--mail-config', $MailConfig) }
& $python @arguments
exit $LASTEXITCODE

param(
    [string]$Config,
    [string]$MailConfig,
    [string]$Directory,
    [string]$ListenAddress,
    [int]$Port,
    [string]$PublicUrl
)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Сначала установите зависимости по инструкции README.md'
}
$arguments = @('-m', 'fresh_storage')
if ($Config) { $arguments += @('--config', $Config) }
elseif (-not $Directory) { $Directory = Join-Path $PSScriptRoot 'data' }
if ($Directory) { $arguments += @('--directory', $Directory) }
if ($ListenAddress) { $arguments += @('--host', $ListenAddress) }
if ($PSBoundParameters.ContainsKey('Port')) { $arguments += @('--port', "$Port") }
if ($PublicUrl) { $arguments += @('--public-url', $PublicUrl) }
if ($MailConfig) { $arguments += @('--mail-config', $MailConfig) }
& $python @arguments
exit $LASTEXITCODE

param([string]$InterfaceAlias = 'Wi-Fi', [switch]$Enable, [switch]$KeepEnabled, [string]$RequestId = 'manual')
$ErrorActionPreference = 'Stop'
$reportDirectory = Join-Path $PSScriptRoot '.mesh-lab'
New-Item -ItemType Directory -Path $reportDirectory -Force | Out-Null
$reportPath = Join-Path $reportDirectory 'ipv6-check.json'
$bindings = @(Get-NetAdapterBinding -Name $InterfaceAlias -ComponentID ms_tcpip6)
if ($bindings.Count -ne 1) { throw 'Укажите один конкретный сетевой интерфейс.' }
$binding = $bindings[0]
$before = [bool]$binding.Enabled
$changed = $false
$restored = $false
if ($Enable -and -not $before) {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Для включения IPv6 Windows требует подтверждения администратора.'
    }
    Enable-NetAdapterBinding -Name $InterfaceAlias -ComponentID ms_tcpip6 -Confirm:$false | Out-Null
    $changed = $true
}
try {
    $globalAddresses = @()
    $attempts = 1
    if ($changed) { $attempts = 30 }
    for ($i = 0; $i -lt $attempts; $i++) {
        $globalAddresses = @(Get-NetIPAddress -InterfaceAlias $InterfaceAlias -AddressFamily IPv6 -AddressState Preferred -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -match '^[23][0-9a-fA-F]{3}:' } | Select-Object -ExpandProperty IPAddress)
        if ($globalAddresses.Count -gt 0) { break }
        if ($changed) { Start-Sleep -Seconds 1 }
    }
    $internetIpv6 = $null
    if ($globalAddresses.Count -gt 0) {
        try {
            $result = & curl.exe -6 --noproxy '*' --silent --fail --connect-timeout 5 --max-time 8 'https://api6.ipify.org?format=json'
            if ($LASTEXITCODE -eq 0) { $internetIpv6 = ($result | ConvertFrom-Json).ip }
        } catch { }
    }
    $report = [ordered]@{
        interface = $InterfaceAlias
        request_id = $RequestId
        checked_at = [DateTime]::UtcNow.ToString('o')
        binding_enabled_before = $before
        changed_for_test = $changed
        global_addresses = $globalAddresses
        outbound_ipv6 = [bool]$internetIpv6
        inbound_verified = $false
        public_ports_opened = $false
    }
} finally {
    if ($changed -and -not $KeepEnabled -and -not $internetIpv6) {
        Disable-NetAdapterBinding -Name $InterfaceAlias -ComponentID ms_tcpip6 -Confirm:$false | Out-Null
        $restored = $true
    }
}
$report['original_binding_restored'] = $restored
$report | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $reportPath -Encoding UTF8
Write-Host "IPv6-проверка сохранена: $reportPath"
Write-Host 'Входящие порты не открывались; внешняя доступность сервера ещё не проверена.'

"""Read-only network diagnostics. Never opens ports or changes router settings."""

import ipaddress
import json
import os
import socket
import subprocess
import urllib.request
from datetime import UTC, datetime

SHARED = ipaddress.ip_network("100.64.0.0/10")


def classify(wan=None, public=None, ipv6=()):
    result = {
        "status": "unknown",
        "title": "Вход из интернета не проверен",
        "detail": "Не удалось прочитать внешний адрес роутера. Публичный DNS и HTTPS ещё не подтверждают входящие подключения.",
    }
    try:
        address = ipaddress.ip_address(wan) if wan else None
        external = ipaddress.ip_address(public) if public else None
    except ValueError:
        return result
    if address and address.version == 4 and address in SHARED:
        result.update(
            status="cgnat",
            title="Прямой вход IPv4 заблокирован: CGNAT",
            detail="Роутер получил общий адрес провайдера. Проброс порта на этом роутере и бесплатный DNS не устранят NAT провайдера. Нужен публичный адрес от провайдера либо внешний посредник со своими условиями трафика.",
        )
    elif address and not address.is_global:
        result.update(
            status="double_nat",
            title="Перед роутером есть ещё один NAT",
            detail="Адрес роутера не является публичным. Нужно проверить вышестоящий роутер или сеть провайдера.",
        )
    elif address and external and address == external:
        result.update(
            status="public_address",
            title="У роутера есть публичный IPv4",
            detail="Следующий этап: DNS, HTTPS, правила входа и запрос из другой сети. Входящая доступность ещё не доказана.",
        )
    elif address:
        result.update(
            status="different_route",
            title="Внешний адрес отличается от адреса роутера",
            detail="Возможны VPN или вышестоящий NAT. Нужна проверка маршрута; входящие подключения не подтверждены.",
        )
    result["global_ipv6"] = []
    for value in ipv6:
        try:
            parsed = ipaddress.ip_address(value)
            if parsed.version == 6 and parsed.is_global:
                result["global_ipv6"].append(str(parsed))
        except ValueError:
            pass
    return result


def inspect_network():
    public = None
    try:
        with urllib.request.urlopen("https://api.ipify.org?format=json", timeout=8) as response:
            public = json.loads(response.read(4096))["ip"]
    except Exception:
        pass
    wan, ipv6, local = None, [], None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("1.1.1.1", 53))
            local = sock.getsockname()[0]
    except OSError:
        pass
    if os.name == "nt":
        # GetExternalIPAddress is read-only. No AddPortMapping or router login.
        script = r"""
$ErrorActionPreference = 'Stop'
function Find-Wan($device) {
 foreach ($service in $device.Services) {
  if ($service.ServiceTypeIdentifier -match 'WAN(IP|PPP)Connection') {
   $output = $null
   try { $null = $service.InvokeAction('GetExternalIPAddress', @(), [ref]$output); if ($output) { return [string]$output } } catch { }
  }
 }
 foreach ($child in $device.Children) { $value = Find-Wan $child; if ($value) { return $value } }
}
$wan = $null
try {
 $finder = New-Object -ComObject 'UPnP.UPnPDeviceFinder'
 foreach ($device in $finder.FindByType('urn:schemas-upnp-org:device:InternetGatewayDevice:1', 0)) { $wan = Find-Wan $device; if ($wan) { break } }
} catch { }
$ipv6 = @(Get-NetIPAddress -AddressFamily IPv6 -AddressState Preferred -ErrorAction SilentlyContinue | Select-Object -ExpandProperty IPAddress)
@{wan=$wan; ipv6=$ipv6} | ConvertTo-Json -Compress
"""
        try:
            output = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            value = json.loads(output.stdout)
            wan, ipv6 = value.get("wan"), value.get("ipv6", [])
        except Exception:
            pass
    result = classify(wan, public, ipv6)
    result.update(wan=wan, public=public, local=local, checked_at=datetime.now(UTC).isoformat())
    return result

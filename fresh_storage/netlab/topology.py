"""Deterministic lab addresses; never routes to the real internet."""

NETWORKS = [
    {
        "id": "home-a",
        "name": "Дом · сеть A",
        "subnet": "10.11.0",
        "wan": "198.18.0.101",
        "kind": "NAT",
        "nat_depth": 1,
        "delay": 8,
        "rate": 100,
    },
    {
        "id": "home-b",
        "name": "Дом · сеть B",
        "subnet": "10.12.0",
        "wan": "198.18.0.102",
        "kind": "NAT",
        "nat_depth": 1,
        "delay": 18,
        "rate": 60,
    },
    {
        "id": "mobile",
        "name": "Мобильная сеть",
        "subnet": "10.21.0",
        "wan": "100.64.0.2",
        "kind": "CGNAT · два NAT",
        "nat_depth": 2,
        "delay": 55,
        "rate": 12,
    },
    {
        "id": "office",
        "name": "Офис",
        "subnet": "10.31.0",
        "wan": "198.18.0.104",
        "kind": "Фильтр TCP",
        "nat_depth": 1,
        "delay": 12,
        "rate": 40,
    },
]
KINDS = ["Windows", "Android", "Linux", "NAS"]


def make_devices(count):
    if type(count) is not int or count not in {12, 24, 48, 64}:
        raise ValueError("Выберите 12, 24, 48 или 64 устройства")
    devices = [
        {
            "id": "relay-a",
            "name": "Посредник A",
            "kind": "Relay",
            "network": "wan",
            "ip": "198.18.0.10",
            "role": "relay",
            "delay": 2,
            "rate": 200,
        },
        {
            "id": "relay-b",
            "name": "Посредник B",
            "kind": "Relay",
            "network": "wan",
            "ip": "198.18.0.11",
            "role": "relay",
            "delay": 2,
            "rate": 200,
        },
    ]
    per_network = count // 4
    for group, network in enumerate(NETWORKS):
        for index in range(per_network):
            owner = group == 0 and index == 0
            kind = "Server" if owner else KINDS[(group + index) % len(KINDS)]
            devices.append(
                {
                    "id": f"device-{group * per_network + index:02d}",
                    "name": "Владелец файлов"
                    if owner
                    else f"{kind} {group * per_network + index + 1:02d}",
                    "kind": kind,
                    "network": network["id"],
                    "ip": network["subnet"] + f".{10 + index}",
                    "role": "owner" if owner else "client",
                    "delay": network["delay"],
                    "rate": network["rate"],
                }
            )
    return devices

import re

import pytest
from fastapi.testclient import TestClient

from fresh_storage.netlab.dashboard import create_lab_app
from fresh_storage.netlab.topology import make_devices


class StandIn:
    def __init__(self):
        self.commands = []

    def snapshot(self):
        return {"running": False, "devices": []}

    def inventory(self):
        return {"ready": True}

    def start(self, count, transport="mesh"):
        devices = make_devices(count)
        self.commands.append(
            ("start", count) if transport == "mesh" else ("start", count, transport)
        )
        return {"devices": devices}

    def stop(self):
        self.commands.append(("stop",))
        return self.snapshot()

    def send(self, value):
        self.commands.append(value)


def test_lab_cannot_be_controlled_by_cross_origin_pages_or_dns_rebinding():
    manager = StandIn()
    app = create_lab_app(manager, port=9030)
    client = TestClient(app, base_url="http://127.0.0.1:9030")
    token = re.search('name="lab-token" content="([^"]+)"', client.get("/").text).group(1)
    assert client.post("/api/start", json={"devices": 64}).status_code == 403
    assert (
        client.post(
            "/api/start",
            json={"devices": 64},
            headers={"X-Lab-Token": token, "Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert client.get("/api/state", headers={"Host": "evil.example:9030"}).status_code == 403
    assert not manager.commands
    client.headers.update({"X-Lab-Token": token, "Origin": "http://127.0.0.1:9030"})
    assert client.post("/api/start", json={"devices": 64}).status_code == 200
    for bad in ["device-00; rm -rf /", "../carrier", "router-home-a"]:
        assert (
            client.post("/api/action", json={"action": "toggle", "device": bad}).status_code == 422
        )
    assert (
        client.post("/api/action", json={"action": "shell", "device": "device-00"}).status_code
        == 422
    )
    assert (
        client.post(
            "/api/action", json={"action": "shape", "device": "device-00", "loss": 100}
        ).status_code
        == 422
    )
    assert manager.commands == [("start", 64)]
    assert client.post("/api/start", json={"devices": 10000}).status_code == 400
    response = client.get("/api/report")
    assert response.status_code == 200 and "attachment" in response.headers["content-disposition"]
    assert "no-store" in response.headers["cache-control"]


@pytest.mark.parametrize("count", [12, 24, 48, 64])
def test_lab_plan_has_disjoint_subnets_and_unique_endpoints(count):
    devices = make_devices(count)
    assert len(devices) == count + 2
    assert len({d["id"] for d in devices}) == len(devices)
    assert len({d["ip"] for d in devices}) == len(devices)
    assert len({d["network"] for d in devices if d["role"] != "relay"}) == 4
    assert sum(d["role"] == "owner" for d in devices) == 1
    assert all(d["ip"].startswith("10.21.") for d in devices if d["network"] == "mobile")


def test_own_zrok_mode_is_explicit_and_never_accepts_arbitrary_commands():
    manager = StandIn()
    with TestClient(create_lab_app(manager, port=9030), base_url="http://127.0.0.1:9030") as client:
        token = re.search('name="lab-token" content="([^"]+)"', client.get("/").text).group(1)
        client.headers.update({"Origin": "http://127.0.0.1:9030", "X-Lab-Token": token})
        assert (
            client.post(
                "/api/start", json={"devices": 12, "transport": "selfhost-zrok"}
            ).status_code
            == 200
        )
        assert manager.commands[-1] == ("start", 12, "selfhost-zrok")
        assert (
            client.post(
                "/api/start", json={"devices": 12, "transport": "selfhost-zrok; echo bad"}
            ).status_code
            == 422
        )
        assert client.post("/api/action", json={"action": "restart-gateway"}).status_code == 200
        assert (
            client.post("/api/action", json={"action": "restart-gateway; echo bad"}).status_code
            == 422
        )

import secrets

import pytest
from fastapi.testclient import TestClient

from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig
from cloud_storage.core.network_directory import NetworkDirectory, parse_network_code


def test_private_directory_isolates_networks_and_never_exposes_management_credentials(tmp_path):
    directory = NetworkDirectory(tmp_path / "directory.db")
    first = directory.create_network("Семья")
    second = directory.create_network("Работа")
    network_id, client = parse_network_code(first["client_code"])
    server = directory.register_server(network_id, first["owner_token"], "Дом", "https://server.example")
    listing = directory.list_servers(network_id, client)
    assert listing["servers"][0]["id"] == server["server_id"]
    assert listing["servers"][0]["online"] is True
    assert "token" not in repr(listing)
    assert "owner_hash" not in repr(listing)
    with pytest.raises(PermissionError):
        directory.list_servers(second["network_id"], client)
    with pytest.raises(PermissionError):
        directory.register_server(network_id, client, "Поддельный", "https://fake.example")
    assert first["owner_token"].encode() not in (tmp_path / "directory.db").read_bytes()
    assert client.encode() not in (tmp_path / "directory.db").read_bytes()


def test_server_invite_is_one_time_but_lost_registration_ack_can_be_retried(tmp_path):
    directory = NetworkDirectory(tmp_path / "directory.db")
    network = directory.create_network("Сеть")
    network_id = network["network_id"]
    code = directory.create_server_invite(network_id, network["owner_token"])["code"]
    _, enrollment = parse_network_code(code, "CSS1")
    publisher = secrets.token_urlsafe(32)
    server_id = "a" * 32
    registered = directory.register_server(network_id, enrollment, "Второй", "https://second.example", server_id, publisher)
    retried = directory.register_server(network_id, enrollment, "Второй", "https://second.example", server_id, publisher)
    assert retried == registered
    with pytest.raises(PermissionError):
        directory.register_server(network_id, enrollment, "Третий", "https://third.example")
    with pytest.raises(PermissionError):
        directory.register_server(network_id, enrollment, "Подмена", "https://fake.example", server_id, secrets.token_urlsafe(32))


def test_only_registered_server_can_update_presence_and_revocation_stops_heartbeats(tmp_path, monkeypatch):
    directory = NetworkDirectory(tmp_path / "directory.db")
    network = directory.create_network("Сеть")
    network_id, client = parse_network_code(network["client_code"])
    server = directory.register_server(network_id, network["owner_token"], "Дом", "https://home.example")
    with pytest.raises(PermissionError):
        directory.heartbeat(network_id, server["server_id"], client, "Подмена", "https://fake.example")
    import time
    now = time.time()
    monkeypatch.setattr("cloud_storage.core.network_directory.time.time", lambda: now + 181)
    assert directory.list_servers(network_id, client)["servers"][0]["online"] is False
    directory.heartbeat(network_id, server["server_id"], server["publisher_token"], "Дом", "https://new.example")
    assert directory.list_servers(network_id, client)["servers"][0]["online"] is True
    directory.revoke_server(network_id, server["server_id"], network["owner_token"])
    assert directory.list_servers(network_id, client)["servers"] == []
    with pytest.raises(PermissionError):
        directory.heartbeat(network_id, server["server_id"], server["publisher_token"], "Дом", "https://home.example")


@pytest.mark.parametrize("url", ["http://server.example", "https://127.0.0.1", "https://192.168.1.1", "https://server.local", "https://user:pass@server.example", "https://server.example/path"])
def test_directory_rejects_addresses_that_cannot_be_used_as_public_cloud_origins(tmp_path, url):
    directory = NetworkDirectory(tmp_path / "directory.db")
    network = directory.create_network("Сеть")
    with pytest.raises(ValueError):
        directory.register_server(network["network_id"], network["owner_token"], "Сервер", url)


def test_directory_http_api_requires_separate_client_and_publisher_credentials(tmp_path):
    app = create_app(CoreConfig(data_directory=tmp_path))
    with TestClient(app) as client:
        created = client.post("/v1/directory/networks", json={"name": "Тестовая сеть"})
        assert created.status_code == 201
        network = created.json()
        network_id, key = parse_network_code(network["client_code"])
        route = f"/v1/directory/networks/{network_id}/servers"
        assert client.get(route).status_code == 404
        assert client.post(route, headers={"Authorization": "Bearer " + key}, json={"name": "Нельзя", "url": "https://fake.example"}).status_code == 404
        server = client.post(route, headers={"Authorization": "Bearer " + network["owner_token"]}, json={"name": "Дом", "url": "https://home.example"})
        assert server.status_code == 201
        listing = client.get(route, headers={"Authorization": "Bearer " + key})
        assert listing.status_code == 200 and len(listing.json()["servers"]) == 1
        assert client.get("/v1/admin/network").status_code == 401

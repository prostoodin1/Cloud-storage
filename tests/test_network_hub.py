import asyncio
import base64
import json
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient
from test_storage import PASSWORD, Mailbox

from fresh_storage.app import create_app
from fresh_storage.network_client import (
    NetworkClient,
    canonical,
    protected_read,
    verified,
)
from fresh_storage.network_hub import Registry, Upstream, create_hub
from fresh_storage.settings import Settings


class FakeZrok:
    def __init__(self):
        self.names, self.envs, self.shares, self.calls = [], [], [], []
        self.counter = 0

    async def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/share/names":
            return 200, self.names
        if path == "/share/name":
            if method == "POST":
                if any(n["name"] == body["name"] for n in self.names):
                    return 409, "taken"
                self.names.append(dict(body, reserved=False))
                return 201, None
            next(n for n in self.names if n["name"] == body["name"]).update(body)
            return 200, None
        if path == "/enable":
            self.counter += 1
            env = {
                "identity": "env-" + str(self.counter),
                "cfg": json.dumps(
                    {"ztAPI": "https://ziti.test", "id": {"key": "private-" + str(self.counter)}}
                ),
            }
            self.envs.append(env)
            return 201, env
        if path == "/share":
            self.counter += 1
            token = "share-" + str(self.counter)
            self.shares.append({"shareToken": token, "envZId": body["envZId"]})
            name = body["nameSelections"][0]["name"]
            next(n for n in self.names if n["name"] == name)["shareToken"] = token
            return 201, {
                "shareToken": token,
                "frontendProxyEndpoints": ["https://" + name + ".files.test"],
            }
        if path == "/shares":
            return 200, {"shares": self.shares}
        if path == "/unshare":
            self.shares[:] = [s for s in self.shares if s["shareToken"] != body["shareToken"]]
            return 200, None
        if path == "/disable":
            self.envs[:] = [e for e in self.envs if e["identity"] != body["identity"]]
            return 200, None
        return 200, {}


def owner(app, mail, email="owner@example.com"):
    client = TestClient(app, base_url="https://hub.test")
    assert client.post("/api/register", json={"email": email}).status_code == 200
    result = client.post("/api/verify", json={"token": mail.token(), "password": PASSWORD})
    assert result.status_code == 200, result.text
    client.headers["X-CSRF-Token"] = result.json()["csrf"]
    return client


@pytest.fixture
def network(tmp_path):
    zrok = FakeZrok()
    registry = Registry(tmp_path / "operator", zrok, "https://hub.test", "files.test")
    mail = Mailbox()
    app = create_hub(Settings(tmp_path / "hub", public_url="https://hub.test"), mail, registry)
    user = owner(app, mail)
    return app, user, registry, zrok, mail


def pair(network, folder):
    app, user, registry, _, _ = network
    device = NetworkClient(folder)
    device.configure({"format": 1, "origin": "https://hub.test", "public_key": registry.public_key})
    path = "/api/network/pair"
    result = user.post(path, json=device.proof(path, port=8800))
    assert result.status_code == 200, result.text
    code = result.json()["user_code"]
    assert user.post("/api/network/approve", json={"code": code}).status_code == 200
    path = "/api/network/binding"
    envelope = user.post(path, json=device.proof(path))
    assert envelope.status_code == 200, envelope.text
    return device, verified(envelope.json(), registry.public_key)


def scoped(user, binding, method, path, body=None):
    return user.request(method, "/api/v2" + path, json=body, headers={"X-TOKEN": binding["token"]})


def test_two_installs_one_account_and_durable_idempotent_enrollment(network, tmp_path):
    _, user, registry, upstream, _ = network
    a, first = pair(network, tmp_path / "a")
    b, second = pair(network, tmp_path / "b")
    assert first["name"] != second["name"] and first["token"] != second["token"]
    for binding in [first, second]:
        result = scoped(user, binding, "POST", "/enable", {})
        assert result.status_code == 201
        again = scoped(user, binding, "POST", "/enable", {})
        assert again.json() == result.json()
    assert len(upstream.envs) == 2
    restarted = Registry(registry.folder, upstream, registry.origin, registry.domain)
    assert restarted.install(a.ident)["name"] == first["name"]
    envelope = asyncio.run(restarted.binding(a.ident))
    assert verified(envelope, restarted.public_key)["token"] == first["token"]
    assert b.ident != a.ident


def test_gateway_denies_cross_device_resources_and_account_operations(network, tmp_path):
    _, user, registry, upstream, _ = network
    a, first = pair(network, tmp_path / "a")
    _, second = pair(network, tmp_path / "b")
    env_a = scoped(user, first, "POST", "/enable", {}).json()["identity"]
    env_b = scoped(user, second, "POST", "/enable", {}).json()["identity"]
    body = {
        "envZId": env_a,
        "shareMode": "public",
        "backendMode": "proxy",
        "target": "http://127.0.0.1:8800",
        "nameSelections": [{"namespaceToken": "public", "name": first["name"]}],
    }
    created = scoped(user, first, "POST", "/share", body)
    assert created.status_code == 201
    assert scoped(user, first, "POST", "/share", body | {"envZId": env_b}).status_code == 403
    assert (
        scoped(user, first, "POST", "/share", body | {"target": "http://10.0.0.1:22"}).status_code
        == 403
    )
    assert (
        scoped(user, first, "POST", "/share", body | {"backendMode": "tcpTunnel"}).status_code
        == 403
    )
    assert (
        scoped(
            user,
            second,
            "DELETE",
            "/unshare",
            {"envZId": env_b, "shareToken": created.json()["shareToken"]},
        ).status_code
        == 403
    )
    assert scoped(user, second, "GET", "/shares").json() == {"shares": []}
    names = scoped(user, second, "GET", "/share/names").json()
    assert len(names) == 1 and names[0]["name"] == second["name"]
    for method, path in [
        ("GET", "/environments"),
        ("GET", "/overview"),
        ("POST", "/disable"),
        ("POST", "/account"),
        ("DELETE", "/share/foreign"),
    ]:
        assert scoped(user, first, method, path, {}).status_code == 403
    assert scoped(user, first, "GET", "/share/names?x=1").status_code == 403
    assert len(upstream.envs) == 2 and registry.install(a.ident)


def test_pairing_requires_verified_owner_csrf_and_nonreplayed_signature(network, tmp_path):
    app, user, registry, _, mail = network
    device = NetworkClient(tmp_path / "a")
    proof = device.proof("/api/network/pair", port=8800)
    result = user.post("/api/network/pair", json=proof)
    code = result.json()["user_code"]
    assert user.post("/api/network/pair", json=proof).status_code == 403
    proof["nonce"] = "0" * 32
    assert user.post("/api/network/pair", json=proof).status_code == 403
    guest = TestClient(app, base_url="https://hub.test")
    assert guest.post("/api/network/approve", json={"code": code}).status_code == 401
    guest.cookies.update(user.cookies)
    assert guest.post("/api/network/approve", json={"code": code}).status_code == 403
    assert user.post("/api/network/approve", json={"code": code}).status_code == 200
    other = owner(app, mail, "other@example.com")
    assert other.post("/api/network/approve", json={"code": code}).status_code == 404
    assert registry.install(device.ident)["owner"]


def test_revoking_one_device_disables_its_identity_only(network, tmp_path):
    _, user, _, upstream, _ = network
    a, first = pair(network, tmp_path / "a")
    _, second = pair(network, tmp_path / "b")
    scoped(user, first, "POST", "/enable", {})
    scoped(user, second, "POST", "/enable", {})
    assert user.post("/api/network/revoke", json={"installation": a.ident}).status_code == 200
    assert scoped(user, first, "GET", "/shares").status_code == 401
    assert scoped(user, second, "GET", "/shares").status_code == 200
    assert len(upstream.envs) == 1


def test_uncertain_enable_fails_closed_instead_of_creating_duplicates(network, tmp_path):
    _, user, registry, upstream, _ = network
    device, binding = pair(network, tmp_path / "a")
    registry.update(device.ident, phase="enabling")
    assert scoped(user, binding, "POST", "/enable", {}).status_code == 409
    assert not upstream.envs


def test_upstream_only_receives_operator_token_and_never_redirects():
    seen = []

    def handler(request):
        assert request.headers["Content-Type"] == "application/zrok.v1+json"
        seen.append(request.headers["X-TOKEN"])
        return httpx.Response(200, json={"controllerVersion": "2.0.12"})

    upstream = Upstream("http://127.0.0.1:18080", "operator-secret", httpx.MockTransport(handler))
    assert asyncio.run(upstream.call("GET", "/versions"))[0] == 200
    assert seen == ["operator-secret"]


def test_signed_global_login_respects_local_approval_and_ticket_replay(network, tmp_path):
    _, user, registry, _, mail = network
    device, binding = pair(network, tmp_path / "owner")
    from fresh_storage.network_client import protected_write

    protected_write(device.binding_path, canonical(binding))
    settings = Settings(tmp_path / "owner", access_mode="closed", minimum_free_bytes=0)
    local = create_app(settings, mail)
    local_client = TestClient(local)
    path = "/api/network/heartbeat"
    assert (
        user.post(path, json=device.proof(path, access_mode="closed", online=True)).status_code
        == 200
    )
    visitor = owner(network[0], mail, "visitor@example.com")
    result = visitor.post("/api/network/join", json={"installation": device.ident})
    ticket = json.loads(base64.urlsafe_b64decode(result.json()["url"].split("cloud-login=")[1]))
    pending = local_client.post("/api/network/join", json=ticket)
    assert pending.status_code == 200 and pending.json()["pending"]
    assert local_client.get("/api/files").status_code == 401
    assert local_client.post("/api/network/join", json=ticket).status_code == 403
    with local.state.db.transaction() as db:
        db.execute("UPDATE users SET approved=1")
    result = visitor.post("/api/network/join", json={"installation": device.ident})
    ticket = json.loads(base64.urlsafe_b64decode(result.json()["url"].split("cloud-login=")[1]))
    assert local_client.post("/api/network/join", json=ticket).json()["csrf"]
    assert local_client.get("/api/files").status_code == 200
    # Different local server cannot redeem this ticket.
    other = NetworkClient(tmp_path / "other")
    other.configure({"format": 1, "origin": "https://hub.test", "public_key": registry.public_key})
    protected_write(other.binding_path, canonical(binding | {"installation": "f" * 64}))
    other_app = create_app(replace(settings, directory=tmp_path / "other"), mail)
    assert TestClient(other_app).post("/api/network/join", json=ticket).status_code == 403


def test_private_native_profile_roundtrip_has_no_plaintext_at_rest(tmp_path):
    client = NetworkClient(tmp_path)
    with client.native_profile() as root:
        folder = root / ".zrok2"
        folder.mkdir()
        (folder / "environment.json").write_text('{"zrok_token":"device-only-token"}')
    assert not list(client.folder.glob("native-*"))
    with client.native_profile() as root:
        assert (
            json.loads((root / ".zrok2/environment.json").read_text())["zrok_token"]
            == "device-only-token"
        )
    if __import__("os").name == "nt":
        assert b"device-only-token" not in client.profile_path.read_bytes()
    assert b"environment.json" in protected_read(client.profile_path)


def test_controller_null_names_on_new_shared_account(network, tmp_path):
    original = network[3].call

    async def null_names(method, path, body=None):
        status, value = await original(method, path, body)
        return (status, None) if path == "/share/names" and not value else (status, value)

    network[3].call = null_names
    _, binding = pair(network, tmp_path / "a")
    assert binding["name"].startswith("cs-")


def test_owner_can_transfer_reserved_address_without_reusing_old_credential(network, tmp_path):
    _, user, registry, _, _ = network
    old, binding = pair(network, tmp_path / "old")
    scoped(user, binding, "POST", "/enable", {})
    new = NetworkClient(tmp_path / "new")
    new.configure({"format": 1, "origin": "https://hub.test", "public_key": registry.public_key})
    path = "/api/network/pair"
    code = user.post(path, json=new.proof(path, port=8800)).json()["user_code"]
    result = user.post("/api/network/transfer", json={"installation": old.ident, "code": code})
    assert result.status_code == 200, result.text
    path = "/api/network/binding"
    result = user.post(path, json=new.proof(path))
    moved = verified(result.json(), registry.public_key)
    assert moved["name"] == binding["name"] and moved["token"] != binding["token"]
    assert scoped(user, binding, "GET", "/shares").status_code == 401


def test_transfer_retry_does_not_change_old_or_new_assignment(network, tmp_path):
    _, user, registry, _, _ = network
    old, binding = pair(network, tmp_path / "old")
    device = NetworkClient(tmp_path / "new")
    path = "/api/network/pair"
    code = user.post(path, json=device.proof(path, port=8800)).json()["user_code"]
    body = {"installation": old.ident, "code": code}
    assert user.post("/api/network/transfer", json=body).status_code == 200
    assert user.post("/api/network/transfer", json=body).status_code == 409
    assert registry.install(device.ident)["name"] == binding["name"]
    assert len(user.get("/api/network/servers").json()["servers"]) == 1


def test_repeated_revoke_does_not_repeat_upstream_disable(network, tmp_path):
    _, user, _, upstream, _ = network
    device, binding = pair(network, tmp_path / "device")
    scoped(user, binding, "POST", "/enable", {})
    body = {"installation": device.ident}
    assert user.post("/api/network/revoke", json=body).status_code == 200
    assert user.post("/api/network/revoke", json=body).status_code == 200
    assert len([c for c in upstream.calls if c[1] == "/disable"]) == 1


def test_server_catalog_uses_owner_chosen_name_and_rejects_controls(network, tmp_path):
    _, user, _, _, _ = network
    device = NetworkClient(tmp_path / "device")
    path = "/api/network/pair"
    assert user.post(path, json=device.proof(path, port=8800, name="bad\nname")).status_code == 422
    result = user.post(path, json=device.proof(path, port=8800, name="Мой NAS"))
    assert (
        user.post("/api/network/approve", json={"code": result.json()["user_code"]}).status_code
        == 200
    )
    assert user.get("/api/network/servers").json()["servers"][0]["name"] == "Мой NAS"

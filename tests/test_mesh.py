import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import asyncssh
import httpx
import pytest
from test_process import ProcessServer
from test_storage import PASSWORD

from fresh_storage.mesh import Endpoint, MeshNode, create_authority, issue_member


def member(root, authority, name, seeds=(), **options):
    folder = root / name
    issue_member(authority, folder)
    config = folder / "network.json"
    value = json.loads(config.read_text())
    value.update(seeds=[vars(seed) for seed in seeds], **options)
    config.write_text(json.dumps(value))
    return config


async def connected(node, count=1):
    async with asyncio.timeout(12):
        while len(node.links) < count:
            await asyncio.sleep(0.05)


def endpoint(node):
    return Endpoint(node.id, "127.0.0.1", node.port)


def test_member_registration_nested_ssh_and_no_arbitrary_forwarding(tmp_path):
    async def scenario():
        authority = tmp_path / "authority"
        create_authority(authority)
        relay = await MeshNode(member(tmp_path, authority, "relay")).start()

        # A tiny backend used only to establish transport behavior, no storage.
        async def echo(reader, writer):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
            writer.close()

        backend = await asyncio.start_server(echo, "127.0.0.1", 0)
        owner = await MeshNode(
            member(tmp_path, authority, "owner", [endpoint(relay)]),
            backend.sockets[0].getsockname()[1],
        ).start()
        client = await MeshNode(member(tmp_path, authority, "client", [endpoint(relay)])).start()
        observed = bytearray()
        original_bridge = relay.bridge

        async def observe_bridge(left_reader, left_writer, right_reader, right_writer):
            class ObservedReader:
                async def read(self, size):
                    data = await left_reader.read(size)
                    if len(observed) < 1024**2:
                        observed.extend(data)
                    return data

            await original_bridge(ObservedReader(), left_writer, right_reader, right_writer)

        relay.bridge = observe_bridge
        try:
            await connected(owner)
            await connected(client)
            assert owner.id in relay.owners
            connection, route = await client.open_owner(owner.id)
            assert route == relay.id
            try:
                reader, writer = await connection.open_connection("cloud-storage", 80)
                payload = b"private-user-data" * 10000
                writer.write(payload)
                await writer.drain()
                assert await asyncio.wait_for(reader.readexactly(len(payload)), 10) == payload
                writer.close()
                with pytest.raises(asyncssh.ChannelOpenError):
                    await connection.open_connection("example.com", 80)
                with pytest.raises(asyncssh.ProcessError):
                    await connection.run("whoami", check=True)
            finally:
                connection.close()
                await connection.wait_closed()
            assert relay.budget.total > len(payload) * 2
            assert observed and b"private-user-data" not in observed
            assert not list((tmp_path / "relay").glob("**/private-user-data*"))
        finally:
            await client.close()
            await owner.close()
            await relay.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(scenario())


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_direct_path_unknown_identity_and_wrong_owner_certificate(tmp_path):
    async def scenario():
        authority = tmp_path / "ca"
        create_authority(authority)
        first = await MeshNode(member(tmp_path, authority, "first")).start()
        second = await MeshNode(member(tmp_path, authority, "second")).start()
        stranger_ca = tmp_path / "stranger-ca"
        create_authority(stranger_ca)
        stranger = await MeshNode(member(tmp_path, stranger_ca, "stranger")).start()
        try:
            connection, route = await first.open_owner(second.id, endpoint(second))
            assert route == "direct"
            connection.close()
            await connection.wait_closed()
            # A node with a perfectly valid but different member certificate cannot
            # impersonate the requested owner, even when its address is reachable.
            with pytest.raises(ConnectionError):
                await first.open_owner(second.id, Endpoint(second.id, "127.0.0.1", first.port))
            options = stranger.client_options()
            options["known_hosts"] = first.known_hosts
            with pytest.raises(asyncssh.PermissionDenied):
                await asyncssh.connect(
                    "127.0.0.1",
                    first.port,
                    host_key_alias=first.id + ".cloud-storage.mesh",
                    **options,
                )
            with pytest.raises(asyncssh.ChannelListenError):
                async with await first.connect(endpoint(second)) as connection:
                    await connection.forward_remote_port("0.0.0.0", 22, "127.0.0.1", 22)
            first.revoked.add(second.id)
            with pytest.raises(asyncssh.PermissionDenied):
                await second.connect(endpoint(first))
        finally:
            await first.close()
            await second.close()
            await stranger.close()

    asyncio.run(scenario())


def test_peer_discovery_reconnect_and_budget(tmp_path):
    async def scenario():
        ca = tmp_path / "ca"
        create_authority(ca)
        relay = await MeshNode(member(tmp_path, ca, "relay")).start()
        port = free_port()
        config = member(tmp_path, ca, "helper", [endpoint(relay)], listen_port=port)
        value = json.loads(config.read_text())
        helper_endpoint = Endpoint(value["id"], "127.0.0.1", port)
        value["advertise"] = vars(helper_endpoint)
        config.write_text(json.dumps(value))
        helper = await MeshNode(config).start()
        client = await MeshNode(
            member(tmp_path, ca, "client", [endpoint(relay)], allow_private_peers=True)
        ).start()
        try:
            await connected(helper)
            await connected(client, 2)
            assert helper.id in client.links
            old = client.links[relay.id]
            old.abort()
            async with asyncio.timeout(12):
                while client.links.get(relay.id) is old or relay.id not in client.links:
                    await asyncio.sleep(0.1)
            assert client.reconnects >= 1
            helper.budget.daily = 64
            await helper.budget.consume(64)
            with pytest.raises(ConnectionError):
                await helper.budget.consume(1)
            helper.budget.save()
            assert not helper.budget.available()
        finally:
            await client.close()
            await helper.close()
            await relay.close()

    asyncio.run(scenario())


def test_relay_policy_is_persistent_and_locked_while_storage_runs(tmp_path):
    from fresh_storage.database import Database
    from fresh_storage.manager import ServerController, create_profile
    from fresh_storage.profile import load_profile
    from fresh_storage.volumes import VolumePool

    ca = tmp_path / "ca"
    create_authority(ca)
    mesh_config = member(tmp_path, ca, "member")
    config = tmp_path / "server.json"
    create_profile(
        config,
        "test",
        tmp_path / "state",
        [tmp_path / "files"],
        free_port(),
        "http://127.0.0.1:8800",
    )
    value = json.loads(config.read_text())
    value["mesh_config"] = str(mesh_config)
    config.write_text(json.dumps(value))
    controller = ServerController(config)
    controller.save_mesh(False, 3, 2)
    node = MeshNode(mesh_config)
    assert (
        not node.help_network
        and node.budget.rate == 3 * 1024**2
        and node.budget.daily == 2 * 1024**3
    )
    policy = controller.snapshot()["mesh_policy"]
    assert set(policy) == {"help_network", "relay_bytes_per_second", "relay_daily_bytes"}
    settings, *_ = load_profile(config)
    with VolumePool(
        settings.directory,
        settings.storage_directories,
        Database(settings.directory / ".server" / "storage.sqlite3"),
    ).leases():
        with pytest.raises(RuntimeError):
            controller.save_mesh(True, 4, 3)
    with pytest.raises(ValueError):
        controller.save_mesh(True, 0, 3)


def test_real_process_file_resume_relay_failover_and_storage_isolation(tmp_path):
    """Owner + two relays in separate OS processes; no direct owner route supplied."""
    ca = tmp_path / "ca"
    create_authority(ca)
    relay_configs = [
        member(tmp_path, ca, name, listen_port=free_port(), relay_bytes_per_second=128 * 1024**2)
        for name in ["relay-a", "relay-b"]
    ]
    endpoints = [
        Endpoint.parse(
            {
                "id": json.loads(p.read_text())["id"],
                "host": "127.0.0.1",
                "port": json.loads(p.read_text())["listen_port"],
            }
        )
        for p in relay_configs
    ]
    owner_config = member(tmp_path, ca, "owner-member", endpoints)
    client_config = member(tmp_path, ca, "client-member", endpoints)
    owner_id = json.loads(owner_config.read_text())["id"]
    processes, logs = [], []
    backend = ProcessServer(tmp_path / "owner-disk")
    backend.profile = tmp_path / "server.json"
    from fresh_storage.manager import create_profile

    create_profile(
        backend.profile,
        "owner",
        backend.root,
        [tmp_path / "owner-files"],
        backend.port,
        backend.origin,
    )
    value = json.loads(backend.profile.read_text())
    value["mesh_config"] = str(owner_config)
    backend.profile.write_text(json.dumps(value))
    try:
        for config in relay_configs:
            log = (config.parent / "process.log").open("wb")
            logs.append(log)
            processes.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-W",
                        "ignore",
                        "-m",
                        "fresh_storage.mesh_cli",
                        "relay",
                        "--member",
                        str(config.parent),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
            )
        backend.start()
        # Test-only mailbox provisions accounts; the actual login below uses the mesh.
        for email in ["alice@example.com", "bob@example.com"]:
            setup = backend.account(email)
            setup.close()

        async def scenario():
            client = await MeshNode(client_config).start()
            connection = listener = None
            try:
                await connected(client, 2)
                async with asyncio.timeout(15):
                    while True:
                        states = [
                            json.loads((await link.run("mesh-status", check=True)).stdout)
                            for link in client.links.values()
                        ]
                        if all(owner_id in state["owners"] for state in states):
                            break
                        await asyncio.sleep(0.1)
                connection, route = await client.open_owner(owner_id)
                listener = await connection.forward_local_port("127.0.0.1", 0, "cloud-storage", 80)
                base = f"http://127.0.0.1:{listener.get_port()}"
                size = int(os.environ.get("MESH_TEST_MIB", "32")) * 1024**2
                block = os.urandom(1024**2)
                sha = hashlib.sha256()
                for _ in range(size // len(block)):
                    sha.update(block)
                start = time.monotonic()
                async with (
                    httpx.AsyncClient(base_url=base, timeout=30) as alice,
                    httpx.AsyncClient(base_url=base, timeout=30) as bob,
                ):
                    for account, email in [(alice, "alice@example.com"), (bob, "bob@example.com")]:
                        response = await account.post(
                            "/api/login", json={"email": email, "password": PASSWORD}
                        )
                        assert response.status_code == 200
                        account.headers["X-CSRF-Token"] = response.json()["csrf"]
                    response = await alice.post(
                        "/api/uploads",
                        json={"name": "mesh-large.bin", "size": size, "sha256": sha.hexdigest()},
                    )
                    assert response.status_code == 200
                    upload = response.json()["id"]
                    response = await alice.put(
                        "/api/uploads/" + upload, content=block, headers={"Upload-Offset": "0"}
                    )
                    assert response.status_code == 200
                    # Lose the relay after a committed chunk. The owner remains alive.
                    index = [e.id for e in endpoints].index(route)
                    processes[index].terminate()
                    await asyncio.to_thread(processes[index].wait, 10)
                listener.close()
                await listener.wait_closed()
                connection.close()
                await connection.wait_closed()
                connection, new_route = await client.open_owner(owner_id)
                assert new_route != route
                listener = await connection.forward_local_port("127.0.0.1", 0, "cloud-storage", 80)
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{listener.get_port()}",
                    timeout=30,
                    cookies=alice.cookies,
                    headers=dict(alice.headers),
                ) as resumed:
                    response = await resumed.get("/api/uploads/" + upload)
                    assert response.status_code == 200 and response.json()["received"] == len(block)
                    for offset in range(len(block), size, len(block)):
                        response = await resumed.put(
                            "/api/uploads/" + upload,
                            content=block,
                            headers={"Upload-Offset": str(offset)},
                        )
                        assert response.status_code == 200, response.text
                    response = await resumed.post("/api/uploads/" + upload + "/complete")
                    assert response.status_code == 200, response.text
                    entry = response.json()["entry"]
                    downloaded = hashlib.sha256()
                    received = 0
                    async with resumed.stream("GET", f"/api/files/{entry}/content") as response:
                        assert response.status_code == 200
                        async for part in response.aiter_bytes():
                            downloaded.update(part)
                            received += len(part)
                    assert received == size and downloaded.hexdigest() == sha.hexdigest()
                    async with httpx.AsyncClient(
                        base_url=str(resumed.base_url), timeout=10, cookies=bob.cookies
                    ) as intruder:
                        assert (
                            await intruder.get(f"/api/files/{entry}/content")
                        ).status_code == 404
                    assert (
                        await resumed.get(
                            f"/api/files/{entry}/content", headers={"Range": "bytes=100-199"}
                        )
                    ).content == block[100:200]
                    report = {
                        "bytes": size,
                        "sha256": sha.hexdigest(),
                        "seconds": round(time.monotonic() - start, 2),
                        "relay_failover": True,
                        "direct_owner_route": False,
                        "processes": 3,
                        "checks": [
                            "mesh login",
                            "upload resume",
                            "relay loss",
                            "alternate relay",
                            "SHA256 download",
                            "Range",
                            "user isolation",
                        ],
                    }
                    if os.environ.get("MESH_REPORT"):
                        Path(os.environ["MESH_REPORT"]).write_text(json.dumps(report, indent=2))
                    print(json.dumps(report))
                    assert (await resumed.delete("/api/files/" + entry)).status_code == 200
                # The relay processes have only enrollment/metadata; owner files are elsewhere.
                for config in relay_configs:
                    allowed = {
                        "identity.key",
                        "identity.user",
                        "identity.host",
                        "authority.pub",
                        "network.json",
                        "process.log",
                        "relay-usage.json",
                    }
                    assert {p.name for p in config.parent.iterdir()} <= allowed
                    assert (
                        not (config.parent / "users").exists()
                        and not (config.parent / "staging").exists()
                    )
            finally:
                if listener:
                    listener.close()
                    await listener.wait_closed()
                if connection:
                    connection.close()
                    await connection.wait_closed()
                await client.close()

        asyncio.run(scenario())
    finally:
        backend.stop()
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
        for log in logs:
            log.close()

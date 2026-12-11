import asyncio
import json
import sqlite3

import asyncssh
import pytest

from fresh_storage.control import atomic_json
from fresh_storage.membership import AutomaticMesh, EnrollmentAuthority, identity_id
from fresh_storage.mesh import SUFFIX, MeshNode, create_authority, issue_member


async def until(predicate):
    async with asyncio.timeout(30):
        while not predicate():
            await asyncio.sleep(0.05)


def seed_bundle(root):
    authority = root / "operator"
    create_authority(authority)
    folder = root / "seed"
    issue_member(authority, folder)
    return authority, folder


def descriptor(path, authority, seed):
    atomic_json(
        path,
        {
            "format": 1,
            "authority": (authority / "authority.pub").read_text(),
            "seeds": [{"id": seed.id, "host": "127.0.0.1", "port": seed.port}],
            "allow_private_peers": True,
        },
    )


def test_automatic_enrollment_helper_route_rejoin_and_opaque_payload(tmp_path):
    async def scenario():
        authority, folder = seed_bundle(tmp_path)
        seed = await MeshNode(
            folder / "network.json", enrollment=EnrollmentAuthority(authority)
        ).start()
        directory = tmp_path / "directory.json"
        descriptor(directory, authority, seed)
        observed = bytearray()

        async def echo(reader, writer):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
            writer.close()

        backend = await asyncio.start_server(echo, "127.0.0.1", 0)
        helper = await AutomaticMesh(tmp_path / "helper", directory).start()
        owner = await AutomaticMesh(
            tmp_path / "owner", directory, backend.sockets[0].getsockname()[1]
        ).start()
        client = await AutomaticMesh(tmp_path / "client", directory).start()
        try:
            await until(
                lambda: (
                    helper.node
                    and owner.id in seed.owners
                    and client.node
                    and helper.id in client.node.virtual
                )
            )
            original = helper.node.bridge

            async def observe(a, b, c, d):
                class Reader:
                    async def read(self, size):
                        data = await a.read(size)
                        observed.extend(data[: max(0, 100000 - len(observed))])
                        return data

                await original(Reader(), b, c, d)

            helper.node.bridge = observe
            # Test a private helper specifically, not a fallback through the seed alone.
            client.node.virtual = {helper.id: seed.id}
            connection, route = await client.open_owner(owner.id)
            try:
                assert route == helper.id
                reader, writer = await connection.open_connection("cloud-storage", 80)
                payload = b"private-user-content-" * 50000
                writer.write(payload)
                await writer.drain()
                assert await asyncio.wait_for(reader.readexactly(len(payload)), 15) == payload
                writer.close()
            finally:
                connection.close()
                await connection.wait_closed()
            assert helper.node.budget.total > len(payload) * 2
            assert b"private-user-content-" not in observed
            ident = helper.id
            await helper.close()
            helper = await AutomaticMesh(tmp_path / "helper", directory).start()
            await until(lambda: helper.node and helper.links)
            assert helper.id == ident
            assert not list((tmp_path / "helper").glob("**/authority.key"))
            with sqlite3.connect(authority / "enrollment.sqlite3") as con:
                assert con.execute("SELECT count(*) FROM members").fetchone()[0] == 3
            await helper.close()
            helper = await AutomaticMesh(tmp_path / "helper", directory, help_network=False).start()
            await until(lambda: helper.node and helper.links and helper.id not in seed.helpers)
            assert helper.node.help_network is False
            connection, route = await client.open_owner(owner.id)
            assert route != helper.id
            connection.close()
            await connection.wait_closed()
        finally:
            await client.close()
            await owner.close()
            await helper.close()
            await seed.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(scenario())


def test_enrollment_session_cannot_access_mesh_and_limits_survive_restart(tmp_path):
    async def scenario():
        authority, folder = seed_bundle(tmp_path)
        issuer = EnrollmentAuthority(authority, per_ip=1)
        seed = await MeshNode(folder / "network.json", enrollment=issuer).start()
        key = asyncssh.generate_private_key("ssh-ed25519")
        ca = (authority / "authority.pub").read_text()
        known = asyncssh.import_known_hosts("@cert-authority *" + SUFFIX + " " + ca)
        try:
            async with asyncssh.connect(
                "127.0.0.1",
                seed.port,
                username="enroll-" + identity_id(key),
                client_keys=[key],
                known_hosts=known,
                host_key_alias=seed.id + SUFFIX,
                agent_path=None,
                config=None,
            ) as conn:
                with pytest.raises(asyncssh.ChannelOpenError):
                    await conn.open_connection("cloud-storage", 80)
                with pytest.raises(asyncssh.ChannelListenError):
                    await conn.forward_remote_port("anything", 443, "127.0.0.1", 9999)
                with pytest.raises(asyncssh.ProcessError):
                    await conn.run("mesh-status", check=True)
                value = json.loads((await conn.run("mesh-enroll", check=True)).stdout)
                assert value["id"] == identity_id(key)
            restored = EnrollmentAuthority(authority, per_ip=1)
            assert restored.issue(key, "127.0.0.1")["id"] == identity_id(key)
            with pytest.raises(ValueError, match="capacity"):
                restored.issue(asyncssh.generate_private_key("ssh-ed25519"), "127.0.0.1")
            with sqlite3.connect(issuer.path) as con:
                con.execute("UPDATE members SET revoked=1")
            with pytest.raises(ValueError, match="revoked"):
                restored.issue(key, "127.0.0.1")
        finally:
            await seed.close()

    asyncio.run(scenario())


def test_unconfigured_installation_and_untrusted_seed_never_join(tmp_path):
    async def scenario():
        node = await AutomaticMesh(tmp_path / "member").start()
        try:
            await until(lambda: node.phase == "unconfigured")
            assert not node.links
            with pytest.raises(ConnectionError):
                await node.open_owner("a" * 32)
        finally:
            await node.close()
        authority, folder = seed_bundle(tmp_path)
        seed = await MeshNode(
            folder / "network.json", enrollment=EnrollmentAuthority(authority)
        ).start()
        other = tmp_path / "other"
        create_authority(other)
        path = tmp_path / "wrong.json"
        descriptor(path, other, seed)
        node = await AutomaticMesh(tmp_path / "member", path).start()
        try:
            await until(lambda: bool(node.error))
            assert not node.links and not (node.folder / "identity.user").exists()
        finally:
            await node.close()
            await seed.close()

    asyncio.run(scenario())


def test_stalled_channel_close_is_aborted_instead_of_blocking_failover():
    class Stalled:
        aborted = False

        def close(self):
            pass

        async def wait_closed(self):
            await asyncio.Event().wait()

        def abort(self):
            self.aborted = True

    async def scenario():
        channel = Stalled()
        async with asyncio.timeout(4):
            await MeshNode.close_connection(channel)
        assert channel.aborted

    asyncio.run(scenario())

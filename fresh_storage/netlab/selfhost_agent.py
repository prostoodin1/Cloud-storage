"""A real native zrok environment and HTTPS client per isolated device."""

import asyncio
import hashlib
import json
import os
import ssl
import sys
import time
from contextlib import suppress
from pathlib import Path

import httpx

from fresh_storage.control import atomic_json
from fresh_storage.zrok import endpoint_message

from .agent import Agent

ZROK = "/opt/cloud-storage-selfhost-lab/bin/zrok2"


async def api_healthy(client, api):
    response = await client.get(
        api + "/api/v2/versions", headers={"Accept": "application/zrok.v1+json"}
    )
    if response.status_code != 200:
        return False
    try:
        value = response.json()
    except ValueError:
        return False
    return (
        isinstance(value, dict)
        and isinstance(value.get("controllerVersion"), str)
        and bool(value["controllerVersion"])
    )


class State:
    def __init__(self):
        self.agent = None

    def snapshot(self):
        agent = self.agent
        return {
            "id": agent.info["mesh_id"],
            "status": "connected" if agent.api_ok and agent.enrolled else "waiting",
            "relays": [agent.info["hub_id"]]
            if agent.api_ok and agent.enrolled and agent.info["role"] != "relay"
            else [],
            "enrollment": "ready" if agent.enrolled else "enrolling",
            "environment_id": agent.environment_id,
            "api": agent.info["api"],
            "public_url": agent.info["public_url"],
            "publication_ready": agent.published,
            "protocol": "self-hosted zrok2",
            "routes": {},
            "served_nodes": [],
            "help_network": False,
            "active_transfers": 0,
            "relay_bytes_today": 0,
            "relay_daily_limit": 0,
            "relay_bytes_per_second": 0,
            "reconnects": 0,
        }


class ZrokAgent(Agent):
    def __init__(self, folder):
        node = State()
        super().__init__(folder, node)
        node.agent = self
        self.api_ok, self.enrolled, self.published = False, False, False
        self.environment_id, self.share = None, None
        self.context = ssl.create_default_context(cafile=self.info["ca"])

    def state(self):
        result = super().state()
        result["zrok"] = result.pop("mesh")
        return result

    async def native(self, *args):
        process = await asyncio.create_subprocess_exec(
            ZROK, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), 45)
        if process.returncode:
            (self.folder / "zrok-error.log").write_bytes(stderr + stdout)
            raise RuntimeError("Native zrok command failed; see private device log")
        return stdout.decode("utf-8", "replace")

    async def execute(self, command):
        if command["action"] != "audit":
            return await super().execute(command)
        hub = self.info["hub_ip"]
        self.audit = {
            "time": time.time(),
            "namespace": os.readlink("/proc/self/ns/net"),
            "owner_direct": await self.probe(command["owner_ip"], 8800),
            "relay_a": await self.probe(hub, 443),
            "relay_b": await self.probe(hub, 3022),
            "ordinary_port": await self.probe(hub, 8080),
            "transport": "self-hosted zrok2",
            "tls_verified": self.api_ok,
        }
        atomic_json(
            self.folder / ("result-" + command["command_id"] + ".json"),
            {"ok": True, "audit": self.audit},
        )

    async def enroll(self):
        if self.info["role"] == "relay":
            self.enrolled = True
            return
        await self.native(
            "enable",
            "--headless",
            "--description",
            self.info["id"],
            "--",
            self.info["enable_token"],
        )
        path = Path("/root/.zrok2/environment.json")
        value = json.loads(path.read_text())
        self.environment_id = value.get("ziti_identity")
        self.enrolled = bool(self.environment_id)
        if not self.enrolled:
            raise RuntimeError("Native zrok did not persist its environment")

    async def publish(self):
        names = json.loads(await self.native("list", "names", "--json"))
        if not any(n.get("name") == "files" and n.get("namespaceToken") == "public" for n in names):
            await self.native("create", "name", "-n", "public", "files")
        log = (self.folder / "publication.log").open("ab", buffering=0)
        self.share = await asyncio.create_subprocess_exec(
            ZROK,
            "share",
            "public",
            "--headless",
            "--force-local",
            "-n",
            "public:files",
            "http://127.0.0.1:8800",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:

            async def read():
                while line := await self.share.stdout.readline():
                    log.write(line)
                    if endpoint_message(line.decode("utf-8", "replace")) == self.info["public_url"]:
                        self.published = True

            self.publication_reader = asyncio.create_task(read())
            async with asyncio.timeout(60):
                while not self.published:
                    if self.share.returncode is not None:
                        raise RuntimeError("Our zrok publication exited")
                    await asyncio.sleep(0.1)
        except BaseException:
            log.close()
            raise

    async def download(self, command):
        received, retries = 0, 0
        digest, started = hashlib.sha256(), time.monotonic()
        route = self.info["hub_id"]
        self.job = {
            "id": command["command_id"],
            "phase": "connecting",
            "bytes": 0,
            "total": command["size"],
            "route": route,
            "retries": 0,
            "speed": 0,
        }
        while received < command["size"] and time.monotonic() - started < 900:
            try:
                headers = {"Range": f"bytes={received}-"} if received else {}
                async with httpx.AsyncClient(
                    verify=self.context, timeout=15, trust_env=False
                ) as client:
                    async with client.stream(
                        "GET",
                        self.info["public_url"] + "/api/public/" + command["token"] + "/content",
                        headers=headers,
                    ) as response:
                        response.raise_for_status()
                        if received and response.status_code != 206:
                            raise ValueError("Range was not honored")
                        self.job["phase"] = "downloading"
                        async for data in response.aiter_bytes(65536):
                            if received + len(data) > command["size"]:
                                raise ValueError("Unexpected body size")
                            digest.update(data)
                            received += len(data)
                            self.job.update(
                                bytes=received,
                                speed=received / max(0.001, time.monotonic() - started),
                            )
            except (OSError, httpx.HTTPError, TimeoutError):
                retries += 1
                self.job.update(phase="reconnecting", retries=retries)
                await asyncio.sleep(0.5)
        good = received == command["size"] and digest.hexdigest() == command["sha256"]
        result = {
            "ok": good,
            "bytes": received,
            "size": command["size"],
            "sha256": digest.hexdigest(),
            "expected_sha256": command["sha256"],
            "seconds": round(time.monotonic() - started, 2),
            "retries": retries,
            "routes": [route],
            "cross_network": True,
            "transport": "self-hosted zrok2",
            "public_url": self.info["public_url"],
        }
        self.job.update(phase="complete" if good else "failed", sha256_ok=good)
        return result

    async def run(self):
        tasks = set()
        try:
            if self.owner:
                await self.start_backend()
            await self.enroll()
            if self.owner:
                await self.publish()
            last_probe = 0
            while True:
                if time.monotonic() - last_probe > 3:
                    try:
                        async with httpx.AsyncClient(
                            verify=self.context, timeout=3, trust_env=False
                        ) as client:
                            self.api_ok = await api_healthy(client, self.info["api"])
                    except (OSError, httpx.HTTPError):
                        self.api_ok = False
                    last_probe = time.monotonic()
                for path in sorted((self.folder / "commands").glob("*.json")):
                    value = json.loads(path.read_text())
                    path.unlink()
                    task = asyncio.create_task(self.execute(value))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                atomic_json(self.folder / "state.json", self.state())
                await asyncio.sleep(0.2)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.share and self.share.returncode is None:
                self.share.terminate()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.share.wait(), 5)
            if self.http:
                await self.http.aclose()
            if self.server:
                self.server.should_exit = True
            if self.task:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.task, 5)


if __name__ == "__main__":
    asyncio.run(ZrokAgent(Path(sys.argv[1])).run())

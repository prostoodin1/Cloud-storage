"""One real process and network stack per visual device; OS labels are roles only."""

import asyncio
import hashlib
import json
import os
import secrets
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path

import httpx
import uvicorn

from fresh_storage.app import create_app
from fresh_storage.control import atomic_json
from fresh_storage.database import now
from fresh_storage.membership import AutomaticMesh, EnrollmentAuthority
from fresh_storage.mesh import Endpoint, MeshNode
from fresh_storage.settings import Settings


class NoExternalMail:
    def send(self, *args):
        raise RuntimeError("Network Lab never sends email")


class Agent:
    def __init__(self, folder, node=None):
        self.folder = folder
        self.info = json.loads((folder / "agent.json").read_text())
        self.owner = self.info["role"] == "owner"
        if node is not None:
            self.node = node
        elif self.info["role"] == "relay":
            self.node = MeshNode(
                folder / "network.json", enrollment=EnrollmentAuthority(folder.parent / "operator")
            )
        else:
            self.node = AutomaticMesh(
                folder, folder / "directory.json", 8800 if self.owner else None
            )
        self.job = None
        self.audit = None
        self.rtt = None
        self.up = True
        self.http = None
        self.server = None
        self.task = None
        self.semaphore = asyncio.Semaphore(1)

    def state(self):
        # Per-namespace NIC counters; not an animation or estimated byte count.
        counters = {}
        for line in Path("/proc/net/dev").read_text().splitlines():
            if line.strip().startswith("eth0:"):
                parts = line.split(":", 1)[1].split()
                counters = {
                    "rx": int(parts[0]),
                    "tx": int(parts[8]),
                    "drops": int(parts[3]) + int(parts[11]),
                }
        return {
            "updated": time.time(),
            "netns": os.readlink("/proc/self/ns/net"),
            "pid": os.getpid(),
            "mesh": self.node.snapshot(),
            "rtt_ms": self.rtt,
            "traffic": counters,
            "job": self.job,
            "audit": self.audit,
        }

    async def local_http(self):
        if not self.http:
            self.http = httpx.AsyncClient(
                base_url="http://127.0.0.1:8800", timeout=60, trust_env=False
            )
            response = await self.http.post(
                "/api/login", json={"email": "owner@lab.invalid", "password": self.info["password"]}
            )
            response.raise_for_status()
            self.http.headers["X-CSRF-Token"] = response.json()["csrf"]
        return self.http

    async def prepare(self, command):
        mib = command["mib"]
        data = secrets.token_bytes(1024**2)
        digest = hashlib.sha256()
        for _ in range(mib):
            digest.update(data)
        http = await self.local_http()
        response = await http.post(
            "/api/uploads",
            json={
                "name": f"netlab-{uuid.uuid4().hex}.bin",
                "size": mib * len(data),
                "sha256": digest.hexdigest(),
            },
        )
        response.raise_for_status()
        upload = response.json()["id"]
        self.job = {"phase": "prepare", "bytes": 0, "total": mib * len(data), "label": f"{mib} МиБ"}
        for index in range(mib):
            response = await http.put(
                "/api/uploads/" + upload,
                content=data,
                headers={"Upload-Offset": str(index * len(data))},
            )
            response.raise_for_status()
            self.job["bytes"] = (index + 1) * len(data)
        response = await http.post("/api/uploads/" + upload + "/complete")
        response.raise_for_status()
        entry = response.json()["entry"]
        response = await http.post("/api/files/" + entry + "/shares", json={"hours": 1})
        response.raise_for_status()
        self.job = None
        return {
            "ok": True,
            "token": response.json()["url"].split("/s/")[1],
            "entry": entry,
            "upload": upload,
            "size": mib * len(data),
            "sha256": digest.hexdigest(),
        }

    async def probe(self, host, port):
        started = time.monotonic()
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 1.5)
            writer.close()
            await writer.wait_closed()
            return {"reachable": True, "ms": round((time.monotonic() - started) * 1000, 1)}
        except (OSError, TimeoutError):
            return {"reachable": False, "ms": round((time.monotonic() - started) * 1000, 1)}

    async def download(self, command):
        received, retries, routes, paths = 0, 0, [], []
        digest, started = hashlib.sha256(), time.monotonic()
        self.job = {
            "id": command["command_id"],
            "phase": "connecting",
            "bytes": 0,
            "total": command["size"],
            "route": None,
            "retries": 0,
            "speed": 0,
        }
        last_received, last_time = 0, started
        while received < command["size"] and time.monotonic() - started < 900:
            connection = listener = None
            try:
                connection, route = await self.node.open_owner(
                    command["owner"],
                    Endpoint.parse(command["direct"]) if command.get("direct") else None,
                )
                if route not in routes:
                    routes.append(route)
                path = {
                    "relay": route,
                    "gateway": self.node.snapshot().get("routes", {}).get(route, {}).get("gateway"),
                }
                if path not in paths:
                    paths.append(path)
                self.job.update(phase="downloading", route=route, routes=routes, paths=paths)
                listener = await connection.forward_local_port("127.0.0.1", 0, "cloud-storage", 80)
                headers = {"Range": f"bytes={received}-"} if received else {}
                async with httpx.AsyncClient(timeout=20, trust_env=False) as http:
                    async with http.stream(
                        "GET",
                        f"http://127.0.0.1:{listener.get_port()}/api/public/{command['token']}/content",
                        headers=headers,
                    ) as response:
                        if response.status_code not in {200, 206} or (
                            received and response.status_code != 206
                        ):
                            raise RuntimeError("HTTP " + str(response.status_code))
                        async for data in response.aiter_bytes(65536):
                            if received + len(data) > command["size"]:
                                raise RuntimeError("Invalid response size")
                            digest.update(data)
                            received += len(data)
                            current = time.monotonic()
                            if current - last_time >= 0.5:
                                self.job["speed"] = (received - last_received) / (
                                    current - last_time
                                )
                                last_time, last_received = current, received
                            self.job["bytes"] = received
            except Exception as error:
                retries += 1
                self.job.update(phase="reconnecting", retries=retries, error=type(error).__name__)
                await asyncio.sleep(0.8)
            finally:
                if listener:
                    listener.close()
                    await listener.wait_closed()
                if connection:
                    connection.close()
                    await connection.wait_closed()
        good = received == command["size"] and digest.hexdigest() == command["sha256"]
        result = {
            "ok": good,
            "bytes": received,
            "size": command["size"],
            "sha256": digest.hexdigest(),
            "expected_sha256": command["sha256"],
            "seconds": round(time.monotonic() - started, 2),
            "retries": retries,
            "routes": routes,
            "paths": paths,
            "cross_network": not bool(command.get("direct")),
        }
        self.job = {
            "phase": "complete" if good else "failed",
            "bytes": received,
            "total": command["size"],
            "route": routes[-1] if routes else None,
            "retries": retries,
            "sha256_ok": good,
            "paths": paths,
            "routes": routes,
            "speed": 0,
        }
        return result

    async def execute(self, command):
        async with self.semaphore:
            try:
                action = command["action"]
                if action == "prepare" and self.owner:
                    result = await self.prepare(command)
                elif action == "download":
                    result = await self.download(command)
                elif action == "audit":
                    self.audit = {
                        "time": time.time(),
                        "namespace": os.readlink("/proc/self/ns/net"),
                        "owner_direct": await self.probe(command["owner_ip"], 2222),
                        "relay_a": await self.probe("198.18.0.10", 2222),
                        "relay_b": await self.probe("198.18.0.11", 2222),
                        "ordinary_port": await self.probe("198.18.0.10", 8080),
                    }
                    result = {"ok": True, "audit": self.audit}
                elif action == "delete" and self.owner:
                    http = await self.local_http()
                    await http.delete("/api/files/" + command["entry"])
                    await http.delete("/api/uploads/" + command["upload"])
                    result = {"ok": True}
                else:
                    raise ValueError("Unknown lab action")
            except Exception as error:
                result = {"ok": False, "error": type(error).__name__ + ": " + str(error)[:150]}
                self.job = {"phase": "failed", "error": result["error"]}
            atomic_json(self.folder / ("result-" + command["command_id"] + ".json"), result)

    async def start_backend(self):
        app = create_app(
            Settings(self.folder / "owner-disk", signup=False, public_url="http://127.0.0.1:8800"),
            NoExternalMail(),
        )
        # Local test fixture only, no HTTP verification bypass and no real mail.
        encoded = await asyncio.to_thread(app.state.accounts.hasher.hash, self.info["password"])
        with app.state.db.transaction() as con:
            con.execute(
                "INSERT INTO users(id,email,password,verified,created) VALUES(?,?,?,?,?)",
                (uuid.uuid4().hex, "owner@lab.invalid", encoded, 1, now()),
            )
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=8800, access_log=False, log_level="error")
        )
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            if self.task.done():
                await self.task
            await asyncio.sleep(0.1)

    async def run(self):
        if self.owner:
            await self.start_backend()
        await self.node.start()
        probe_server = None
        if self.info["role"] == "relay":

            async def probe(reader, writer):
                writer.write(b"NETWORK-LAB-ONLY\n")
                await writer.drain()
                writer.close()

            probe_server = await asyncio.start_server(probe, "0.0.0.0", 8080)
        running = set()
        last_rtt = 0
        try:
            while True:
                for path in sorted((self.folder / "commands").glob("*.json")):
                    command = json.loads(path.read_text())
                    path.unlink()
                    task = asyncio.create_task(self.execute(command))
                    running.add(task)
                    task.add_done_callback(running.discard)
                if time.monotonic() - last_rtt > 4 and self.node.links:
                    link = next(iter(self.node.links.values()))
                    started = time.monotonic()
                    try:
                        await link.run("mesh-status", timeout=1.5)
                        self.rtt = round((time.monotonic() - started) * 1000, 1)
                    except Exception:
                        self.rtt = None
                    last_rtt = time.monotonic()
                atomic_json(self.folder / "state.json", self.state())
                await asyncio.sleep(0.4)
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            await self.node.close()
            if probe_server:
                probe_server.close()
                await probe_server.wait_closed()
            if self.http:
                await self.http.aclose()
            if self.server:
                self.server.should_exit = True
            if self.task:
                with suppress(Exception):
                    await asyncio.wait_for(self.task, 5)


if __name__ == "__main__":
    asyncio.run(Agent(Path(sys.argv[1])).run())

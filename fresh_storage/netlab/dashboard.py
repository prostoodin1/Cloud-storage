"""Loopback-only UI and Windows -> isolated WSL lab control. No host firewall edits."""

import json
import os
import secrets
import subprocess
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from fresh_storage.control import atomic_json

from .topology import make_devices


def decoded(data):
    return data.decode("utf-16-le" if b"\x00" in data else "utf-8", errors="replace").strip()


class LabManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.process = None
        self.state = {
            "running": False,
            "devices": [],
            "networks": [],
            "events": [],
            "transfers": [],
            "phase": "stopped",
            "mode": "linux-netns",
        }
        self.distro = os.environ.get("CLOUD_STORAGE_LAB_DISTRO")
        self.python = os.environ.get(
            "CLOUD_STORAGE_LAB_PYTHON", "/opt/cloud-storage-network-lab/venv/bin/python"
        )
        self.repo = Path(__file__).resolve().parents[2]
        self.last_error = None
        self.stderr = []
        self.run_id = None

    def inventory(self):
        if os.name != "nt":
            return {
                "ready": False,
                "message": "Этот запускатель рассчитан на Windows + WSL2. Linux fabric можно запустить отдельно через unshare.",
            }
        try:
            result = subprocess.run(
                ["wsl.exe", "--list", "--quiet"], capture_output=True, timeout=8
            )
            distros = decoded(result.stdout).splitlines()
            if not self.distro and distros:
                self.distro = distros[0].strip()
            if not self.distro:
                raise RuntimeError("Не найдена Linux-среда WSL2")
            result = subprocess.run(
                [
                    "wsl.exe",
                    "-d",
                    self.distro,
                    "-u",
                    "root",
                    "--exec",
                    self.python,
                    "-c",
                    'import asyncssh,fastapi,httpx; print("READY")',
                ],
                capture_output=True,
                timeout=15,
            )
            ready = result.returncode == 0 and b"READY" in result.stdout
            return {
                "ready": ready,
                "distro": self.distro,
                "message": "Linux network namespaces + iptables + tc"
                if ready
                else "Нужно подготовить отдельное окружение стенда по NETLAB.md",
            }
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as error:
            return {"ready": False, "message": str(error)}

    def snapshot(self):
        with self.lock:
            value = json.loads(json.dumps(self.state))
            value["error"] = self.last_error
            value["run_id"] = self.run_id
            value["distro"] = self.distro
            return value

    def start(self, count, transport="mesh"):
        if transport not in {"mesh", "selfhost-zrok"}:
            raise ValueError("Неизвестный транспорт стенда")
        make_devices(count)
        with self.lock:
            if self.process and self.process.poll() is None:
                raise ValueError("Стенд уже работает; сначала остановите его")
            inventory = self.inventory()
            if not inventory["ready"]:
                raise ValueError(inventory["message"])
            if transport == "selfhost-zrok":
                check = subprocess.run(
                    [
                        "wsl.exe",
                        "-d",
                        self.distro,
                        "-u",
                        "root",
                        "--exec",
                        "test",
                        "-x",
                        "/opt/cloud-storage-selfhost-lab/bin/zrok2",
                    ],
                    capture_output=True,
                    timeout=10,
                )
                if check.returncode:
                    raise ValueError("Подготовьте собственный zrok через prepare-selfhost-lab.ps1")
            source = subprocess.run(
                [
                    "wsl.exe",
                    "-d",
                    self.distro,
                    "--exec",
                    "wslpath",
                    "-a",
                    "-u",
                    self.repo.as_posix(),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            ).stdout.strip()
            self.run_id = uuid.uuid4().hex
            self.last_error = None
            self.stderr = []
            self.state = {
                "running": False,
                "phase": "building",
                "progress": 0,
                "devices": [],
                "networks": [],
                "events": [],
                "transfers": [],
                "transport": transport,
            }
            arguments = [
                "wsl.exe",
                "-d",
                self.distro,
                "-u",
                "root",
                "--exec",
                "unshare",
                "-m",
                "-n",
                "-p",
                "-f",
                "--mount-proc",
                "--propagation",
                "private",
                "env",
                "PYTHONPATH=" + source,
                self.python,
                "-W",
                "ignore",
                "-u",
                "-m",
                "fresh_storage.netlab.selfhost"
                if transport == "selfhost-zrok"
                else "fresh_storage.netlab.fabric",
                "--devices",
                str(count),
                "--run",
                "/opt/cloud-storage-network-lab/runs/" + self.run_id,
            ]
            kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            self.process = subprocess.Popen(
                arguments,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **kwargs,
            )
            process = self.process
            self.reader = threading.Thread(target=self.read, args=(process,), daemon=True)
            self.reader.start()
            threading.Thread(target=self.read_errors, args=(process,), daemon=True).start()
        return self.snapshot()

    def read_errors(self, process):
        for line in process.stderr:
            with self.lock:
                self.stderr.append(line.strip())
                self.stderr = self.stderr[-12:]

    def read(self, process):
        for line in process.stdout:
            try:
                value = json.loads(line)
            except ValueError:
                continue
            with self.lock:
                if self.process is not process:
                    return
                kind = value.get("type")
                if kind == "state":
                    self.state = value | {"phase": "running"}
                elif kind == "progress":
                    self.state.update(
                        phase="building", message=value["message"], progress=value["progress"]
                    )
                elif kind == "stopped":
                    self.state.update(running=False, phase="stopped", message=value["message"])
                    for device in self.state.get("devices", []):
                        device["alive"] = False
                    report_dir = self.repo / ".mesh-lab" / "netlab-reports"
                    atomic_json(report_dir / (self.run_id + ".json"), self.snapshot())
        process.wait()
        with self.lock:
            if self.process is process:
                self.state["running"] = False
                self.state["phase"] = "stopped" if process.returncode == 0 else "failed"
                if process.returncode and not self.last_error:
                    self.last_error = (
                        "\n".join(self.stderr[-5:]) or f"WSL завершился: {process.returncode}"
                    )

    def send(self, value):
        with self.lock:
            if not self.process or self.process.poll() is not None:
                raise ValueError("Сначала запустите стенд")
            self.process.stdin.write(json.dumps(value) + "\n")
            self.process.stdin.flush()

    def stop(self):
        with self.lock:
            process = self.process
            if not process or process.poll() is not None:
                return self.snapshot()
            self.send({"action": "stop"})
            self.state["phase"] = "stopping"
        try:
            process.wait(timeout=20)
            self.reader.join(timeout=2)
        except subprocess.TimeoutExpired:
            # Closing the input is a second graceful stop signal to the Linux supervisor.
            process.stdin.close()
            self.last_error = "Стенд ещё завершает процессы; повторный запуск пока запрещён"
        return self.snapshot()


class Start(BaseModel):
    devices: int = 24
    transport: Literal["mesh", "selfhost-zrok"] = "mesh"


class Action(BaseModel):
    action: str = Field(pattern="^(transfer|batch|toggle|shape|audit|restart-gateway)$")
    device: str | None = Field(default=None, pattern="^(device-[0-9]{2}|relay-[ab])$")
    mib: int = Field(default=16, ge=1, le=512)
    down: bool | None = None
    delay: int = Field(default=0, ge=0, le=500)
    loss: int = Field(default=0, ge=0, le=20)
    rate: int = Field(default=50, ge=1, le=1000)


def create_lab_app(manager=None, port=9030):
    manager = manager or LabManager()
    token = secrets.token_urlsafe(32)

    @asynccontextmanager
    async def lifespan(app):
        yield
        import asyncio

        await asyncio.to_thread(manager.stop)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.lab_manager = manager

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if request.headers.get("host") not in allowed:
            return JSONResponse(
                {"detail": "Only the loopback laboratory hostname is accepted"}, status_code=403
            )
        if request.method not in {"GET", "HEAD"}:
            if request.headers.get("origin") not in {
                f"http://{host}" for host in allowed
            } or not secrets.compare_digest(request.headers.get("x-lab-token", ""), token):
                return JSONResponse(
                    {"detail": "Local laboratory authorization required"}, status_code=403
                )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'"
        )
        return response

    @app.get("/")
    def index():
        return HTMLResponse(
            (Path(__file__).parent / "web" / "index.html")
            .read_text(encoding="utf-8")
            .replace("__LAB_TOKEN__", token)
        )

    @app.get("/api/state")
    def state():
        return manager.snapshot()

    @app.get("/api/environment")
    def environment():
        return manager.inventory()

    @app.post("/api/start")
    def start(value: Start):
        try:
            return (
                manager.start(value.devices)
                if value.transport == "mesh"
                else manager.start(value.devices, transport=value.transport)
            )
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            raise HTTPException(400, str(error)) from None

    @app.post("/api/stop")
    def stop():
        return manager.stop()

    @app.post("/api/action")
    def action(value: Action):
        try:
            manager.send(value.model_dump(exclude_none=True))
            return {"ok": True}
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            raise HTTPException(400, str(error)) from None

    @app.get("/api/report")
    def report():
        return JSONResponse(
            manager.snapshot(),
            headers={"Content-Disposition": 'attachment; filename="network-lab-report.json"'},
        )

    app.mount("/assets", StaticFiles(directory=Path(__file__).parent / "web"), name="assets")
    return app

"""Linux-only supervisor, launched inside PRIVATE mount/net/PID namespaces.

Only this private namespace receives bridges, routes and firewall rules. Child
devices and routers each have their own netns. No host routing/firewall changes.
"""

import argparse
import asyncio
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from fresh_storage.control import atomic_json
from fresh_storage.membership import identity_id, prepare_identity
from fresh_storage.mesh import create_authority, issue_member

from .topology import NETWORKS, make_devices


def command(*args, namespace=None, capture=False, check=True):
    prefix = ["ip", "netns", "exec", namespace] if namespace else []
    result = subprocess.run(prefix + list(args), capture_output=True, text=True, timeout=15)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]}: {result.stderr.strip()[:300]}")
    return result.stdout.strip() if capture else result.returncode


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


class Fabric:
    def __init__(self, root, count):
        self.root, self.devices = Path(root), make_devices(count)
        self.processes, self.logs = {}, []
        self.down, self.transfers, self.events = set(), [], []
        self.jobs, self.pending = {}, set()
        self.stopping = False
        self.created = time.time()
        self.owner = next(item for item in self.devices if item["role"] == "owner")
        self.secret = secrets.token_urlsafe(32)
        self.bridge_number = 0
        self.owns_root = False

    def event(self, message):
        self.events.append({"time": time.time(), "message": message})
        self.events = self.events[-80:]

    def namespace(self, name):
        command("ip", "netns", "add", name)
        command("ip", "link", "set", "lo", "up", namespace=name)

    def wire(self, parent_namespace, bridge, child, child_interface):
        self.bridge_number += 1
        left, right = f"v{self.bridge_number}a", f"v{self.bridge_number}b"
        command("ip", "link", "add", left, "type", "veth", "peer", "name", right)
        command("ip", "link", "set", right, "netns", child)
        if parent_namespace:
            command("ip", "link", "set", left, "netns", parent_namespace)
        command("ip", "link", "set", left, "master", bridge, namespace=parent_namespace)
        command("ip", "link", "set", left, "up", namespace=parent_namespace)
        command("ip", "link", "set", right, "name", child_interface, namespace=child)
        command("ip", "link", "set", child_interface, "up", namespace=child)
        return left

    def bridge(self, namespace, name, address):
        command("ip", "link", "add", name, "type", "bridge", namespace=namespace)
        command("ip", "address", "add", address, "dev", name, namespace=namespace)
        command("ip", "link", "set", name, "up", namespace=namespace)

    def nat(self, namespace, restricted=False):
        command("sysctl", "-qw", "net.ipv4.ip_forward=1", namespace=namespace)
        command("iptables", "-P", "FORWARD", "DROP", namespace=namespace)
        command(
            "iptables",
            "-A",
            "FORWARD",
            "-i",
            "lan",
            "-o",
            "lan",
            "-j",
            "ACCEPT",
            namespace=namespace,
        )
        command(
            "iptables",
            "-A",
            "FORWARD",
            "-m",
            "conntrack",
            "--ctstate",
            "ESTABLISHED,RELATED",
            "-j",
            "ACCEPT",
            namespace=namespace,
        )
        rule = ["iptables", "-A", "FORWARD", "-i", "lan", "-o", "wan"]
        if restricted:
            rule += ["-p", "tcp", "--dport", "2222"]
        command(*rule, "-j", "ACCEPT", namespace=namespace)
        command(
            "iptables",
            "-t",
            "nat",
            "-A",
            "POSTROUTING",
            "-o",
            "wan",
            "-j",
            "MASQUERADE",
            namespace=namespace,
        )

    def shape(self, device, delay=None, loss=0, rate=None):
        delay = device["delay"] if delay is None else delay
        rate = device["rate"] if rate is None else rate
        command(
            "tc",
            "qdisc",
            "replace",
            "dev",
            "eth0",
            "root",
            "netem",
            "delay",
            f"{delay}ms",
            "loss",
            f"{loss}%",
            "rate",
            f"{rate}mbit",
            namespace=device["id"],
        )
        device.update(delay=delay, rate=rate, loss=loss)
        if device.get("upstream_if"):
            command(
                "tc",
                "qdisc",
                "replace",
                "dev",
                device["upstream_if"],
                "root",
                "netem",
                "delay",
                f"{delay}ms",
                "loss",
                f"{loss}%",
                "rate",
                f"{rate}mbit",
                namespace=device.get("upstream_ns"),
            )

    def build(self, network_only=False):
        # Refuse to alter the initial WSL netns even if someone invokes us directly.
        interfaces = json.loads(command("ip", "-j", "address", capture=True))
        if os.geteuid() != 0 or {item["ifname"] for item in interfaces} != {"lo"}:
            raise RuntimeError("Запускайте fabric только через unshare с отдельной сетью")
        self.root.mkdir(parents=True, exist_ok=False)
        self.owns_root = True
        os.chmod(self.root, 0o700)
        Path("/run/netns").mkdir(exist_ok=True)
        command("mount", "-t", "tmpfs", "cloud-storage-netlab", "/run/netns")
        command("ip", "link", "set", "lo", "up")
        self.bridge(None, "internet", "198.18.0.1/24")
        # Carrier NAT: the mobile router's WAN is itself behind a second NAT.
        self.namespace("carrier")
        self.wire(None, "internet", "carrier", "wan")
        command("ip", "address", "add", "198.18.0.103/24", "dev", "wan", namespace="carrier")
        self.bridge("carrier", "lan", "100.64.0.1/24")
        self.nat("carrier")
        for net in NETWORKS:
            router = "router-" + net["id"]
            self.namespace(router)
            self.wire(
                "carrier" if net["id"] == "mobile" else None,
                "lan" if net["id"] == "mobile" else "internet",
                router,
                "wan",
            )
            command("ip", "address", "add", net["wan"] + "/24", "dev", "wan", namespace=router)
            command(
                "ip",
                "route",
                "add",
                "default",
                "via",
                "100.64.0.1" if net["id"] == "mobile" else "198.18.0.1",
                namespace=router,
            )
            self.bridge(router, "lan", net["subnet"] + ".1/24")
            self.nat(router, restricted=net["id"] == "office")
        create_authority(self.root / "operator")
        for index, device in enumerate(self.devices):
            self.namespace(device["id"])
            network = next((net for net in NETWORKS if net["id"] == device["network"]), None)
            device["upstream_if"] = self.wire(
                "router-" + network["id"] if network else None,
                "lan" if network else "internet",
                device["id"],
                "eth0",
            )
            device["upstream_ns"] = "router-" + network["id"] if network else None
            command(
                "ip", "address", "add", device["ip"] + "/24", "dev", "eth0", namespace=device["id"]
            )
            command(
                "ip",
                "route",
                "add",
                "default",
                "via",
                network["subnet"] + ".1" if network else "198.18.0.1",
                namespace=device["id"],
            )
            self.shape(device)
            folder = self.root / device["id"]
            device["mesh_id"] = (
                issue_member(self.root / "operator", folder)
                if device["role"] == "relay"
                else identity_id(prepare_identity(folder))
            )
            device["netns"] = command(
                "readlink", "/proc/self/ns/net", namespace=device["id"], capture=True
            )
            device["nat_depth"] = network["nat_depth"] if network else 0
            device["folder"] = folder
            (folder / "commands").mkdir()
            emit(
                {
                    "type": "progress",
                    "message": f"Изолирую устройства: {index + 1}/{len(self.devices)}",
                    "progress": (index + 1) / len(self.devices),
                }
            )
        if network_only:
            return
        relays = [
            {"id": d["mesh_id"], "host": d["ip"], "port": 2222}
            for d in self.devices
            if d["role"] == "relay"
        ]
        for device in self.devices:
            if device["role"] != "relay":
                atomic_json(
                    device["folder"] / "directory.json",
                    {
                        "format": 1,
                        "authority": (self.root / "operator" / "authority.pub").read_text(),
                        "seeds": relays,
                        "allow_private_peers": True,
                    },
                )
            config = device["folder"] / "network.json"
            value = json.loads(config.read_text()) if config.exists() else {}
            value.update(
                listen_host="0.0.0.0" if device["role"] in {"owner", "relay"} else "127.0.0.1",
                listen_port=2222 if device["role"] in {"owner", "relay"} else 0,
                seeds=[] if device["role"] == "relay" else relays,
                relay_bytes_per_second=32 * 1024**2,
                relay_daily_bytes=8 * 1024**3,
                max_transfers=64,
                virtual_helpers=True,
            )
            atomic_json(config, value)
            agent = {key: value for key, value in device.items() if key != "folder"}
            if device["role"] == "owner":
                agent["password"] = self.secret
            atomic_json(device["folder"] / "agent.json", agent)
        for device in self.devices:
            log = (device["folder"] / "agent.log").open("ab", buffering=0)
            self.logs.append(log)
            self.processes[device["id"]] = subprocess.Popen(
                [
                    "ip",
                    "netns",
                    "exec",
                    device["id"],
                    sys.executable,
                    "-W",
                    "ignore",
                    "-u",
                    "-m",
                    "fresh_storage.netlab.agent",
                    str(device["folder"]),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )
        self.event(
            f"Созданы {len(self.devices)} отдельных netns, 4 LAN и двойной NAT мобильной сети"
        )

    def submit(self, device, value):
        ident = secrets.token_hex(8)
        atomic_json(
            device["folder"] / "commands" / (ident + ".json"), value | {"command_id": ident}
        )
        return ident

    async def wait_result(self, device, ident, timeout=180):
        path = device["folder"] / ("result-" + ident + ".json")
        async with asyncio.timeout(timeout):
            while not path.exists():
                if self.processes[device["id"]].poll() is not None:
                    raise RuntimeError("Агент завершился: " + device["id"])
                await asyncio.sleep(0.2)
            return json.loads(path.read_text())

    async def transfer(self, target, mib, batch=False):
        targets = (
            [d for d in self.devices if d["role"] == "client" and d["id"] not in self.down]
            if batch
            else [target]
        )
        owner_command = self.submit(self.owner, {"action": "prepare", "mib": mib})
        self.event(f"Готовлю синтетический файл {mib} МиБ у владельца")
        try:
            prepared = await self.wait_result(self.owner, owner_command)
            if not prepared.get("ok"):
                raise RuntimeError(prepared.get("error", "Ошибка подготовки"))
            for device in targets:
                ident = self.submit(
                    device,
                    {
                        "action": "download",
                        "owner": self.owner["mesh_id"],
                        "direct": {
                            "id": self.owner["mesh_id"],
                            "host": self.owner["ip"],
                            "port": 2222,
                        }
                        if device["network"] == self.owner["network"]
                        else None,
                        "token": prepared["token"],
                        "sha256": prepared["sha256"],
                        "size": prepared["size"],
                        "label": f"{mib} МиБ",
                    },
                )
                self.jobs[ident] = {
                    "device": device,
                    "entry": prepared["entry"],
                    "upload": prepared["upload"],
                }
            self.event(
                f"Передача запущена для {len(targets)} устройств; данные идут по настоящим TCP-соединениям"
            )
        except Exception as error:
            self.event("Передача не запущена: " + str(error))

    async def handle(self, value):
        action = value.get("action")
        if action == "stop":
            self.stopping = True
            return
        device = next((d for d in self.devices if d["id"] == value.get("device")), None)
        if action in {"transfer", "batch"}:
            mib = value.get("mib", 16)
            if (
                type(mib) is not int
                or not 1 <= mib <= 512
                or (action == "transfer" and (not device or device["role"] != "client"))
            ):
                raise ValueError("Выберите клиента и размер 1–512 МиБ")
            if len(self.pending) >= 2:
                raise ValueError("Уже готовятся две передачи")
            task = asyncio.create_task(self.transfer(device, mib, action == "batch"))
            self.pending.add(task)
            task.add_done_callback(self.pending.discard)
        elif action == "toggle" and device:
            down = value.get("down", device["id"] not in self.down)
            command("ip", "link", "set", "eth0", "down" if down else "up", namespace=device["id"])
            (self.down.add if down else self.down.discard)(device["id"])
            self.event(f"{device['name']}: интерфейс {'выключен' if down else 'включён'}")
        elif action == "shape" and device:
            delay, loss, rate = value.get("delay", 0), value.get("loss", 0), value.get("rate", 50)
            if (
                not all(type(x) is int for x in [delay, loss, rate])
                or not 0 <= delay <= 500
                or not 0 <= loss <= 20
                or not 1 <= rate <= 1000
            ):
                raise ValueError("Недопустимый сетевой профиль")
            self.shape(device, delay, loss, rate)
            self.event(
                f"{device['name']}: задержка {delay} мс, потери {loss}%, канал {rate} Мбит/с"
            )
        elif action == "audit" and device:
            self.submit(device, {"action": "audit", "owner_ip": self.owner["ip"]})
        else:
            raise ValueError("Неизвестная команда")

    def snapshot(self):
        devices = []
        for item in self.devices:
            path = item["folder"] / "state.json"
            state = json.loads(path.read_text()) if path.exists() else {}
            devices.append(
                {key: value for key, value in item.items() if key != "folder"}
                | state
                | {
                    "powered": item["id"] not in self.down,
                    "alive": self.processes[item["id"]].poll() is None,
                }
            )
        for ident, job in list(self.jobs.items()):
            device = job["device"]
            path = device["folder"] / ("result-" + ident + ".json")
            if path.exists():
                result = json.loads(path.read_text())
                self.transfers.append(
                    {"id": ident, "device": device["id"], "time": time.time()} | result
                )
                self.jobs.pop(ident)
                if not any(other["entry"] == job["entry"] for other in self.jobs.values()):
                    self.submit(
                        self.owner,
                        {"action": "delete", "entry": job["entry"], "upload": job["upload"]},
                    )
                self.event(
                    f"{device['name']}: "
                    + ("SHA-256 совпал" if result.get("ok") else "передача остановилась")
                )
        return {
            "type": "state",
            "running": True,
            "mode": "linux-netns",
            "started": self.created,
            "devices": devices,
            "networks": NETWORKS,
            "events": self.events,
            "transfers": self.transfers[-100:],
            "pending": len(self.jobs) + len(self.pending),
            "fabric_netns": os.readlink("/proc/self/ns/net"),
            "physical_internet": False,
            "isolation": {
                "unique_device_netns": len({d["netns"] for d in devices}),
                "device_count": len(devices),
                "routers": 5,
            },
        }

    def cleanup_files(self):
        base = Path("/opt/cloud-storage-network-lab/runs").resolve()
        target = self.root.resolve()
        if self.owns_root and target != base and target.is_relative_to(base):
            shutil.rmtree(target)

    async def close_agents(self):
        for process in self.processes.values():
            if process.poll() is None:
                process.terminate()
        for process in self.processes.values():
            try:
                await asyncio.to_thread(process.wait, 5)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait, 5)
        for log in self.logs:
            log.close()

    async def run(self):
        try:
            self.build()
        except BaseException:
            await self.close_agents()
            self.cleanup_files()
            raise
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def line_input():
            for line in sys.stdin:
                try:
                    value = json.loads(line)
                    loop.call_soon_threadsafe(queue.put_nowait, value)
                except ValueError:
                    continue
            loop.call_soon_threadsafe(queue.put_nowait, {"action": "stop"})

        import threading

        threading.Thread(target=line_input, daemon=True).start()
        for sig in [signal.SIGTERM, signal.SIGINT]:
            loop.add_signal_handler(sig, lambda: queue.put_nowait({"action": "stop"}))
        try:
            while not self.stopping:
                try:
                    value = await asyncio.wait_for(queue.get(), 0.5)
                    await self.handle(value)
                except TimeoutError:
                    pass
                except Exception as error:
                    self.event(str(error))
                emit(self.snapshot())
                if time.time() - self.created > 6 * 3600:
                    self.stopping = True
        finally:
            for task in self.pending:
                task.cancel()
            await asyncio.gather(*self.pending, return_exceptions=True)
            await self.close_agents()
            self.cleanup_files()
            emit(
                {
                    "type": "stopped",
                    "message": "Агенты остановлены; приватные сети удаляются с пространством имён",
                }
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--devices", type=int, default=24)
    args = parser.parse_args()
    base = Path("/opt/cloud-storage-network-lab/runs").resolve()
    if not args.run.resolve().is_relative_to(base) or args.run.resolve() == base:
        raise ValueError("Run directory outside the laboratory")
    asyncio.run(Fabric(args.run, args.devices).run())


if __name__ == "__main__":
    main()

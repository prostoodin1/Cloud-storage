"""Repeat real isolated-network scenarios against a running loopback dashboard."""

import argparse
import json
import re
import time
from pathlib import Path

import httpx


def wait(client, predicate, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = client.get("/api/state").json()
        if value.get("phase") == "failed":
            raise RuntimeError(value.get("error"))
        if predicate(value):
            return value
        time.sleep(0.5)
    raise TimeoutError("Network Lab scenario timed out")


def verify(url, count, failover_mib, report, stop=False, gateway_failure=False):
    def key(item):
        return item.get("id") or (item["device"], item["time"], item.get("sha256"))

    with httpx.Client(base_url=url, timeout=40, trust_env=False) as client:
        token = re.search('name="lab-token" content="([^"]+)"', client.get("/").text).group(1)
        client.headers.update({"Origin": url.rstrip("/"), "X-Lab-Token": token})
        state = client.get("/api/state").json()
        if state.get("running") and state.get("pending"):
            raise RuntimeError("Дождитесь завершения текущих передач перед проверкой")
        if state.get("running") and len(state["devices"]) != count + 2:
            raise ValueError("Остановите стенд или выберите число устройств текущего запуска")
        if not state.get("running") and state.get("phase") != "building":
            client.post("/api/start", json={"devices": count}).raise_for_status()
        state = wait(
            client,
            lambda s: (
                len(s.get("devices", [])) == count + 2
                and all(
                    d.get("mesh")
                    and d.get("alive")
                    and (
                        d["role"] == "relay"
                        or (
                            len(d["mesh"]["relays"]) >= 2 and d["mesh"].get("enrollment") == "ready"
                        )
                    )
                    for d in s.get("devices", [])
                )
            ),
        )
        ids = [d["netns"] for d in state["devices"]]
        assert len(set(ids)) == count + 2 and state["fabric_netns"] not in ids
        targets = {
            kind: next(
                d for d in state["devices"] if d["network"] == kind and d["role"] == "client"
            )
            for kind in ["home-a", "mobile", "office"]
        }
        for device in targets.values():
            client.post(
                "/api/action", json={"action": "audit", "device": device["id"]}
            ).raise_for_status()
        state = wait(
            client,
            lambda s: all(
                next(d for d in s["devices"] if d["id"] == target["id"]).get("audit")
                for target in targets.values()
            ),
        )
        audits = {
            kind: next(d for d in state["devices"] if d["id"] == target["id"])["audit"]
            for kind, target in targets.items()
        }
        assert audits["home-a"]["owner_direct"]["reachable"]
        assert not audits["mobile"]["owner_direct"]["reachable"]
        assert (
            not audits["office"]["ordinary_port"]["reachable"]
            and audits["office"]["relay_a"]["reachable"]
        )
        before = {key(t) for t in state["transfers"]}
        client.post("/api/action", json={"action": "batch", "mib": 1}).raise_for_status()
        state = wait(
            client,
            lambda s: len([t for t in s["transfers"] if key(t) not in before]) >= count - 1,
            180,
        )
        batch = [t for t in state["transfers"] if key(t) not in before]
        assert len(batch) == count - 1 and all(
            r["ok"] and r["sha256"] == r["expected_sha256"] for r in batch
        )
        result = {
            "devices": count + 2,
            "unique_netns": len(set(ids)),
            "audits": audits,
            "batch_success": len(batch),
            "failover": None,
            "auto_enrolled": sum(d["mesh"].get("enrollment") == "ready" for d in state["devices"]),
            "private_helpers_used": [
                d["id"]
                for d in state["devices"]
                if d["role"] != "relay" and d["mesh"].get("relay_bytes_today", 0) > 0
            ],
        }
        if failover_mib:
            mobile = targets["mobile"]["id"]
            before = {key(t) for t in state["transfers"]}
            client.post(
                "/api/action", json={"action": "transfer", "device": mobile, "mib": failover_mib}
            ).raise_for_status()
            state = wait(
                client,
                lambda s: any(
                    d["id"] == mobile
                    and (d.get("job") or {}).get("total") == failover_mib * 1024**2
                    and (d.get("job") or {}).get("phase") == "downloading"
                    and d["job"]["bytes"] >= 1024**2
                    for d in s["devices"]
                ),
            )
            device = next(d for d in state["devices"] if d["id"] == mobile)
            failed_id = device["job"]["route"]
            if gateway_failure:
                failed_id = (
                    device["mesh"].get("routes", {}).get(failed_id, {}).get("gateway") or failed_id
                )
            relay = next(d for d in state["devices"] if d["mesh_id"] == failed_id)
            if gateway_failure:
                assert relay["role"] == "relay"
            try:
                client.post(
                    "/api/action", json={"action": "toggle", "device": relay["id"], "down": True}
                ).raise_for_status()
                state = wait(
                    client, lambda s: any(key(t) not in before for t in s["transfers"]), 300
                )
                transfer = state["transfers"][-1]
                assert transfer["ok"] and transfer["retries"] >= 1
                assert len(transfer.get("paths", transfer["routes"])) >= 2
                transfer["failed_node"] = relay["id"]
                transfer["failure_kind"] = "gateway" if gateway_failure else "helper"
                result["failover"] = transfer
            finally:
                client.post(
                    "/api/action", json={"action": "toggle", "device": relay["id"], "down": False}
                ).raise_for_status()
            state = wait(
                client,
                lambda s: all(
                    d["role"] == "relay" or len(d.get("mesh", {}).get("relays", [])) >= 2
                    for d in s["devices"]
                ),
            )
            before = {key(t) for t in state["transfers"]}
            client.post(
                "/api/action", json={"action": "transfer", "device": mobile, "mib": 1}
            ).raise_for_status()
            state = wait(client, lambda s: any(key(t) not in before for t in s["transfers"]), 180)
            after = next(t for t in state["transfers"] if key(t) not in before)
            assert after["ok"] and after["sha256"] == after["expected_sha256"]
            result["after_recovery"] = after
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        if stop:
            client.post("/api/stop", json={}).raise_for_status()
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Network Lab: проверка настоящих изолированных сетей"
    )
    parser.add_argument("--url", default="http://127.0.0.1:9030")
    parser.add_argument("--devices", type=int, choices=[12, 24, 48, 64], default=24)
    parser.add_argument("--failover-mib", type=int, choices=[0, 16, 32, 64, 128], default=0)
    parser.add_argument("--report", type=Path, default=Path(".mesh-lab/netlab-proof.json"))
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--gateway-failure", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            verify(
                args.url,
                args.devices,
                args.failover_mib,
                args.report,
                args.stop,
                args.gateway_failure,
            ),
            ensure_ascii=False,
        )
    )

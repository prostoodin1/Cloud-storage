"""Verify own zrok through real NATs; optional aggregate transfer beyond 5 GB."""

import argparse
import json
import math
import re
from pathlib import Path

import httpx

from .verify import wait


def key(item):
    return item.get("id") or (item["device"], item["time"])


def verify(url, count, report, quota=False, failover_mib=64):
    with httpx.Client(base_url=url, timeout=45, trust_env=False) as client:
        token = re.search('name="lab-token" content="([^"]+)"', client.get("/").text).group(1)
        client.headers.update({"Origin": url.rstrip("/"), "X-Lab-Token": token})
        state = client.get("/api/state").json()
        if state.get("running") and (
            state.get("transport") != "selfhost-zrok" or len(state["devices"]) != count + 2
        ):
            raise RuntimeError("Остановите другой стенд перед проверкой собственного zrok")
        if not state.get("running") and state.get("phase") != "building":
            client.post(
                "/api/start", json={"devices": count, "transport": "selfhost-zrok"}
            ).raise_for_status()
        state = wait(
            client,
            lambda s: (
                len(s.get("devices", [])) == count + 2
                and all(
                    d.get("alive") and d.get("zrok", {}).get("status") == "connected"
                    for d in s.get("devices", [])
                )
                and any(
                    d["role"] == "owner" and d["zrok"].get("publication_ready")
                    for d in s.get("devices", [])
                )
            ),
            timeout=240,
        )
        assert state["selfhost"]["hosted_service"] is False
        assert state["selfhost"]["limits_enforcing"] is False
        assert state["selfhost"]["isolation"]["no_default_route"]
        interfaces = set(state["selfhost"]["isolation"]["wan_interfaces"])
        assert {"lo", "internet"}.issubset(interfaces)
        # Bridge-side veth endpoints are required by the isolated topology.
        assert all(
            name in {"lo", "internet"} or re.fullmatch(r"v[0-9]+a", name) for name in interfaces
        )
        envs = [d["zrok"].get("environment_id") for d in state["devices"] if d["role"] != "relay"]
        assert all(envs) and len(set(envs)) == count + 1
        assert len({d["netns"] for d in state["devices"]}) == count + 2
        targets = [d for d in state["devices"] if d["role"] == "client"]
        assert len(targets) == count
        for network in ["home-b", "mobile", "office"]:
            d = next(d for d in targets if d["network"] == network)
            client.post(
                "/api/action", json={"action": "audit", "device": d["id"]}
            ).raise_for_status()
        state = wait(
            client,
            lambda s: all(
                any(d["network"] == n and d.get("audit") for d in s["devices"])
                for n in ["home-b", "mobile", "office"]
            ),
        )
        audits = {
            n: next(d["audit"] for d in state["devices"] if d["network"] == n and d.get("audit"))
            for n in ["home-b", "mobile", "office"]
        }
        assert all(
            a["relay_a"]["reachable"]
            and a["relay_b"]["reachable"]
            and a["tls_verified"]
            and not a["owner_direct"]["reachable"]
            and not a["ordinary_port"]["reachable"]
            for a in audits.values()
        )
        previous = {key(t) for t in state["transfers"]}
        client.post("/api/action", json={"action": "batch", "mib": 1}).raise_for_status()
        state = wait(
            client,
            lambda s: len([t for t in s["transfers"] if key(t) not in previous]) >= len(targets),
            180,
        )
        batch = [t for t in state["transfers"] if key(t) not in previous]
        assert len(batch) == count and all(
            t["ok"] and t["sha256"] == t["expected_sha256"] for t in batch
        )
        result = {
            "devices": count + 2,
            "independent_native_environments": len(envs),
            "unique_netns": count + 2,
            "api": state["selfhost"]["api"],
            "hosted_service": False,
            "limits_enforcing": False,
            "isolation": state["selfhost"]["isolation"],
            "batch_success": len(batch),
            "audits": audits,
        }
        if failover_mib:
            mobile = next(d for d in targets if d["network"] == "mobile")["id"]
            previous = {key(t) for t in state["transfers"]}
            client.post(
                "/api/action", json={"action": "transfer", "device": mobile, "mib": failover_mib}
            ).raise_for_status()
            state = wait(
                client,
                lambda s: any(
                    d["id"] == mobile
                    and (d.get("job") or {}).get("phase") == "downloading"
                    and d["job"].get("bytes", 0) >= 1024**2
                    for d in s["devices"]
                ),
            )
            received = next(d["job"]["bytes"] for d in state["devices"] if d["id"] == mobile)
            client.post("/api/action", json={"action": "restart-gateway"}).raise_for_status()
            state = wait(client, lambda s: any(key(t) not in previous for t in s["transfers"]), 300)
            transfer = next(t for t in state["transfers"] if key(t) not in previous)
            assert (
                transfer["ok"]
                and transfer["retries"] >= 1
                and transfer["sha256"] == transfer["expected_sha256"]
            )
            result["gateway_recovery"] = {"bytes_before_restart": received, "transfer": transfer}
        if quota:
            profiles = [
                {k: d.get(k, 0) for k in ["id", "delay", "loss", "rate"]} for d in state["devices"]
            ]
            try:
                for d in profiles:
                    client.post(
                        "/api/action",
                        json={
                            "action": "shape",
                            "device": d["id"],
                            "delay": 1,
                            "rate": 1000,
                            "loss": 0,
                        },
                    ).raise_for_status()
                previous = {key(t) for t in state["transfers"]}
                mib = math.ceil(6 * 1024 / count)
                client.post("/api/action", json={"action": "batch", "mib": mib}).raise_for_status()
                state = wait(
                    client,
                    lambda s: len([t for t in s["transfers"] if key(t) not in previous]) >= count,
                    900,
                )
                transfers = [t for t in state["transfers"] if key(t) not in previous]
                assert len(transfers) == count and all(
                    t["ok"] and t["sha256"] == t["expected_sha256"] for t in transfers
                )
                total = sum(t["bytes"] for t in transfers)
                assert total > 5 * 1024**3
                result["over_5_gb"] = {
                    "bytes": total,
                    "files": count,
                    "file_mib": mib,
                    "all_sha256_ok": True,
                    "hub_traffic": state["devices"][0].get("traffic"),
                }
            finally:
                for d in profiles:
                    client.post(
                        "/api/action",
                        json={
                            "action": "shape",
                            "device": d["id"],
                            "delay": d["delay"],
                            "loss": d["loss"],
                            "rate": d["rate"],
                        },
                    ).raise_for_status()
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Проверить свой zrok2 в настоящих виртуальных сетях"
    )
    parser.add_argument("--url", default="http://127.0.0.1:9030")
    parser.add_argument("--devices", type=int, choices=[12, 24, 48, 64], default=12)
    parser.add_argument("--quota-proof", action="store_true")
    parser.add_argument("--failover-mib", type=int, choices=[0, 16, 32, 64, 128], default=64)
    parser.add_argument("--report", type=Path, default=Path(".mesh-lab/selfhost-proof.json"))
    args = parser.parse_args()
    print(
        json.dumps(
            verify(args.url, args.devices, args.report, args.quota_proof, args.failover_mib),
            ensure_ascii=False,
        )
    )

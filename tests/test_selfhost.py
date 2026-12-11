import hashlib
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import padding

from fresh_storage.netlab.prepare_selfhost import download
from fresh_storage.netlab.selfhost import SelfHostFabric
from fresh_storage.selfhost_setup import initialize


def test_own_controller_has_no_hosted_limits_and_lab_ca_is_real(tmp_path):
    fabric = SelfHostFabric(tmp_path / "run", 12)
    fabric.root.mkdir()
    hub = fabric.root / "relay-a"
    hub.mkdir()
    fabric.hub["folder"] = hub
    config = fabric.controller_config().read_text()
    assert "enforcing: false" in config and "environments: -1" in config and "shares: -1" in config
    assert "api-v2.zrok.io" not in config and "sqlite3" in config
    fabric.certificates()
    ca = x509.load_pem_x509_certificate((fabric.root / "ca.crt").read_bytes())
    server = x509.load_pem_x509_certificate((hub / "gateway.crt").read_bytes())
    ca.public_key().verify(
        server.signature,
        server.tbs_certificate_bytes,
        padding.PKCS1v15(),
        server.signature_hash_algorithm,
    )
    assert server.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.DNSName) == ["*.cloud-storage.test"]
    assert not list(fabric.root.glob("ca*.key"))
    assert len({d["id"] for d in fabric.devices}) == 14


def test_bootstrap_failures_do_not_put_operator_secrets_in_errors(tmp_path, monkeypatch):
    fabric = SelfHostFabric(tmp_path / "run", 12)
    fabric.root.mkdir()
    fabric.hub["folder"] = fabric.root / "relay-a"
    secret = fabric.admin_token
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="denied " + secret, stderr=""),
    )
    with pytest.raises(RuntimeError) as error:
        fabric.cli(["zrok2", "enable", secret])
    assert secret not in str(error.value)

    def timeout(*args, **kw):
        raise subprocess.TimeoutExpired(["zrok2", "enable", secret], 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(RuntimeError) as error:
        fabric.cli(["zrok2", "enable", secret])
    assert secret not in str(error.value)


def test_prep_download_rejects_bad_hash_and_reuses_verified_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: io.BytesIO(b"tampered"))
    path = tmp_path / "tool.tar.gz"
    with pytest.raises(ValueError, match="SHA-256"):
        download("https://example.test/tool", "0" * 64, path)
    assert not path.exists() and not path.with_suffix(".partial").exists()
    path.write_bytes(b"correct")

    def no_network(*args, **kwargs):
        raise AssertionError("verified cache must not redownload")

    monkeypatch.setattr("urllib.request.urlopen", no_network)
    download("https://example.test/tool", hashlib.sha256(b"correct").hexdigest(), path)


def test_deployment_generates_private_secrets_and_public_descriptor_once(tmp_path):
    for name in [
        "compose.yml",
        "entrypoint-init.bash",
        "compose.caddy.yml",
        "compose.public.yml",
        "compose.pinned.json",
        "Caddyfile.public",
    ]:
        (tmp_path / name).write_text("fixture")
    for domain in ["https://foo.test", "foo.test:443", "../bad", "a;echo.test"]:
        with pytest.raises(ValueError):
            initialize(tmp_path, domain)
    assert not (tmp_path / ".env").exists()
    value = initialize(tmp_path, "share.example.test")
    original = (tmp_path / ".env").read_bytes()
    secrets = dict(
        line.split("=", 1)
        for line in original.decode().splitlines()
        if line and not line.startswith("#")
    )
    public = (tmp_path / "client-network.json").read_text()
    for key in ["ZROK2_ADMIN_TOKEN", "ZITI_PWD", "ZROK2_DB_PASSWORD", "ZROK2_AMQP_PASSWORD"]:
        assert len(secrets[key]) == 64 and secrets[key] not in public
    assert value["required_public_tcp_ports"] == [443, 1280, 3022]
    assert value["status"] == "not_externally_verified"
    with pytest.raises(ValueError):
        initialize(tmp_path, "different.example.test")
    assert (tmp_path / ".env").read_bytes() == original


def test_operator_bundle_keeps_upstream_sources_and_pins_images():
    root = Path(__file__).parents[1] / "selfhost" / "zrok2"
    source = json.loads((root / "upstream.json").read_text())
    for name, sha in source["files"].items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == sha
    values = json.loads((root / "compose.pinned.json").read_text())
    assert len(values["services"]) == 10
    assert all("@sha256:" in s["image"] for s in values["services"].values())
    public = (root / "Caddyfile.public").read_text()
    assert "tls_insecure_skip_verify" not in public


def test_native_api_check_does_not_confuse_console_html_with_controller():
    import asyncio

    import httpx

    from fresh_storage.netlab.selfhost_agent import api_healthy

    async def scenario():
        def good(request):
            assert request.url.path == "/api/v2/versions"
            assert request.headers["accept"] == "application/zrok.v1+json"
            return httpx.Response(200, json={"controllerVersion": "v2.0.12"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(good)) as client:
            assert await api_healthy(client, "https://api.example.test")
        for status in [200, 202]:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda r, status=status: httpx.Response(status, text="<html>console</html>")
                )
            ) as client:
                assert not await api_healthy(client, "https://api.example.test")

    asyncio.run(scenario())

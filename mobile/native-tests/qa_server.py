import json
import secrets
from pathlib import Path

from fastapi.testclient import TestClient
from starlette.responses import JSONResponse
from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig

HERE = Path(__file__).resolve().parent


def factory():
    app = create_app(CoreConfig(
        data_directory=HERE / "data", port=18780,
        cloudflare_enabled=True, cloudflare_port=18781,
        cloudflare_executable="missing-test-cloudflared", remote_pairing_enabled=True,
        server_name="Cloud Storage — тест телефона",
    ))
    @app.middleware("http")
    async def inject_test_fault(request, call_next):
        fault_file = HERE / "faults.json"
        faults = json.loads(fault_file.read_text()) if fault_file.exists() else {}
        upload_route = request.url.path.startswith("/v1/uploads/") or request.url.path.endswith("/uploads")
        if faults.get("fail_uploads") and upload_route:
            return JSONResponse({"detail": "synthetic upload outage"}, status_code=503)
        response = await call_next(request)
        if faults.get("lose_next_ack") and request.method == "PATCH" and upload_route and response.status_code < 300:
            faults["lose_next_ack"] = False
            fault_file.write_text(json.dumps(faults))
            return JSONResponse({"detail": "synthetic lost acknowledgement"}, status_code=503)
        return response
    return app


if __name__ == "__main__":
    app = factory()
    client = TestClient(app)
    manager = {"Authorization": "Bearer " + app.state.runtime.secrets.manager_token}
    password = secrets.token_urlsafe(15)
    result = client.post("/v1/admin/users", headers=manager, json={
        "username": "phoneqa", "display_name": "Тест телефона", "quota_gib": 1,
        "password": password,
    })
    result.raise_for_status()
    payload = result.json()
    with app.state.runtime.database.transaction() as connection:
        connection.execute("UPDATE storage_roots SET min_free_bytes=0,max_fill_percent=99")
    device = client.post("/v1/auth/device-login", json={
        "username": "phoneqa", "password": password,
        "device_name": "QA reference PC", "platform": "Windows",
    }).json()
    client.post("/v1/admin/devices/" + device["device"]["id"] + "/approve", headers=manager).raise_for_status()
    client.put("/v1/spaces/" + payload["personal_space"]["id"] + "/files/phone-check.txt",
               headers={"Authorization": "Bearer " + device["device_token"], "Content-Type": "text/plain"},
               content=b"Cloud Storage native Android documents test\n").raise_for_status()
    (HERE / "credentials.json").write_text(json.dumps({
        "username": "phoneqa", "password": password,
        "user_id": payload["user"]["id"], "space_id": payload["personal_space"]["id"],
    }), encoding="utf-8")
    print("Isolated phone test account created")

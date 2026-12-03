import time

from fastapi.testclient import TestClient

from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig


def test_password_login_returns_persistent_session_without_bypassing_device_approval(tmp_path):
    config = CoreConfig(data_directory=tmp_path)
    app = create_app(config)
    client = TestClient(app)
    manager = {"Authorization": "Bearer " + app.state.runtime.secrets.manager_token}
    created = client.post("/v1/admin/users", headers=manager, json={
        "username": "rememberqa", "password": "synthetic-password-for-test",
        "display_name": "QA", "quota_gib": 1,
    })
    assert created.status_code == 201
    result = client.post("/v1/auth/device-login", json={
        "username": "rememberqa", "password": "synthetic-password-for-test",
        "device_name": "QA phone", "platform": "Android", "remember": True,
    })
    assert result.status_code == 201
    data = result.json()
    assert 29 * 86400 < data["remote_session_expires_at"] - time.time() <= 30 * 86400
    assert "synthetic-password" not in result.text
    headers = {"Authorization": "Bearer " + data["device_token"],
               "X-Cloud-Remote-Session": data["remote_session_token"]}
    assert client.get("/v1/spaces", headers=headers).status_code == 403
    device_id = data["device"]["id"]
    assert client.post(f"/v1/admin/devices/{device_id}/approve", headers=manager).status_code == 200
    assert client.get("/v1/spaces", headers=headers).status_code == 200
    restarted = create_app(config)
    user_id = data["device"]["user_id"]
    restarted.state.runtime.repository.credentials.verify_remote_session(
        data["remote_session_token"], user_id=user_id, device_id=device_id,
        password_version=restarted.state.runtime.repository.user_password_version(user_id),
    )
    assert TestClient(restarted).get("/v1/spaces", headers=headers).status_code == 200

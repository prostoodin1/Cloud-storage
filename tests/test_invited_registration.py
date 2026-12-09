from fastapi.testclient import TestClient

from cloud_storage.core.api import create_app
from cloud_storage.core.config import CoreConfig


def test_invited_registration_creates_member_and_trusted_first_device_only_once(tmp_path):
    app = create_app(CoreConfig(data_directory=tmp_path))
    with TestClient(app) as client:
        manager = {"Authorization": "Bearer " + app.state.runtime.secrets.manager_token}
        invitation = client.post("/v1/admin/registration-invitations", headers=manager, json={}).json()
        body = {"invitation": invitation["code"], "username": "inviteduser", "password": "synthetic-password",
                "device_name": "Test phone", "platform": "Android", "role": "admin"}
        registered = client.post("/v1/auth/register", json=body)
        assert registered.status_code == 201
        data = registered.json()
        assert data["device"]["status"] == "trusted"
        user = app.state.runtime.repository.get_user(data["device"]["user_id"])
        assert user.role == "member"
        assert user.quota_bytes == 1024**3
        headers = {"Authorization": "Bearer " + data["device_token"], "X-Cloud-Remote-Session": data["remote_session_token"]}
        assert client.get("/v1/spaces", headers=headers).status_code == 200
        assert client.post("/v1/auth/register", json={**body, "username": "seconduser"}).status_code == 422
        assert "synthetic-password" not in registered.text
        assert client.post("/v1/auth/register", json={**body, "invitation": "wrong"}).status_code == 422


def test_failed_account_creation_rolls_back_invitation_consumption(tmp_path):
    app = create_app(CoreConfig(data_directory=tmp_path))
    with TestClient(app) as client:
        manager = {"Authorization": "Bearer " + app.state.runtime.secrets.manager_token}
        assert client.post("/v1/admin/users", headers=manager, json={"username": "already", "password": "synthetic-password", "display_name": "QA", "quota_gib": 1}).status_code == 201
        invite = client.post("/v1/admin/registration-invitations", headers=manager, json={}).json()["code"]
        body = {"invitation": invite, "username": "already", "password": "synthetic-password", "device_name": "QA", "platform": "Windows"}
        assert client.post("/v1/auth/register", json=body).status_code == 409
        assert client.post("/v1/auth/register", json={**body, "username": "different"}).status_code == 201


def test_directory_json_limit_and_private_no_cache_headers(tmp_path):
    app = create_app(CoreConfig(data_directory=tmp_path))
    with TestClient(app) as client:
        response = client.post("/v1/directory/networks", json={"name": "Private"})
        assert response.status_code == 201
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["vary"] == "Authorization"
        assert client.post("/v1/directory/networks", content=b"x" * (16384 + 1)).status_code == 413
        assert client.post("/v1/auth/register", content=b"x" * (16384 + 1)).status_code == 413

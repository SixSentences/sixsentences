"""First-run setup: the first owner of a local workspace is created in the browser."""

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from sixsentences_server.api.app import create_app
from sixsentences_server.config import Settings
from sixsentences_server.core.db import User, db_session

OWNER = {
    "email": "Owner@Example.org",
    "password": "StrongPass123!",
    "name": "Ada",
    "org_name": "Ada's Lab",
}


def _user_count() -> int:
    with db_session() as session:
        return int(session.scalar(select(func.count()).select_from(User)) or 0)


def test_signup_status_reports_the_registration_setting(settings: Settings) -> None:
    client = TestClient(create_app())
    assert client.get("/auth/signup-status").json() == {"enabled": True}
    settings.self_signup = False
    assert client.get("/auth/signup-status").json() == {"enabled": False}


def test_local_workspace_creates_its_first_owner_and_signs_it_in(settings: Settings) -> None:
    settings.deployment_mode = "local"
    client = TestClient(create_app())
    assert client.get("/auth/setup").json() == {"required": True, "available": True}

    created = client.post("/auth/setup", json=OWNER)

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["user"]["email"] == "owner@example.org"
    assert body["user"]["role"] == "owner"
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200, me.text
    assert me.json()["email"] == "owner@example.org"
    assert client.get("/auth/setup").json() == {"required": False, "available": False}


def test_setup_closes_once_any_account_exists(settings: Settings) -> None:
    settings.deployment_mode = "local"
    client = TestClient(create_app())
    assert client.post("/auth/setup", json=OWNER).status_code == 201

    second = client.post(
        "/auth/setup",
        json={**OWNER, "email": "intruder@example.org", "org_name": "Other"},
    )

    assert second.status_code == 409
    assert _user_count() == 1


def test_setup_is_refused_outside_local_mode(settings: Settings) -> None:
    settings.deployment_mode = "tls"
    client = TestClient(create_app())
    assert client.get("/auth/setup").json() == {"required": True, "available": False}

    refused = client.post("/auth/setup", json=OWNER)

    assert refused.status_code == 403
    assert "create-owner" in refused.json()["detail"]
    assert _user_count() == 0


def test_setup_rejects_weak_passwords_and_malformed_email(settings: Settings) -> None:
    settings.deployment_mode = "local"
    client = TestClient(create_app())

    weak = client.post("/auth/setup", json={**OWNER, "password": "abcdefghijkl"})
    malformed = client.post("/auth/setup", json={**OWNER, "email": "not an email"})

    assert weak.status_code == 400
    assert malformed.status_code == 422
    assert _user_count() == 0

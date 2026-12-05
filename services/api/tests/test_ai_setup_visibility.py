"""A workspace without a configured AI model says so instead of asking to retry."""

from fastapi.testclient import TestClient

from sixsentences_server.api.app import create_app
from sixsentences_server.config import Settings
from sixsentences_server.core.db import init_db
from sixsentences_server.llm.models import AI_NOT_CONFIGURED_MESSAGE, ai_unavailable_message
from sixsentences_server.ops.doctor import run_doctor


def _client() -> TestClient:
    client = TestClient(create_app())
    registered = client.post(
        "/auth/register",
        json={
            "email": "owner@example.org",
            "password": "StrongPass123!",
            "org_name": "Acme",
            "name": "Owner",
        },
    )
    assert registered.status_code == 201, registered.text
    client.headers["Authorization"] = f"Bearer {registered.json()['token']}"
    return client


def test_model_catalog_reports_whether_ai_is_configured(settings: Settings) -> None:
    client = _client()
    assert client.get("/models").json()["ai_available"] is False

    settings.gemini_api_key = "configured-test-key"
    assert client.get("/models").json()["ai_available"] is False

    settings.gemini_data_processing_confirmed = True
    assert client.get("/models").json()["ai_available"] is True


def test_quick_answer_without_ai_names_the_missing_setup(settings: Settings) -> None:
    client = _client()

    created = client.post(
        "/runs", json={"question": "What is self-attention?", "mode": "ask", "language": "en"}
    )

    assert created.status_code == 202, created.text
    run = client.get(f"/runs/{created.json()['public_id']}").json()
    assert run["status"] == "failed"
    assert run["error"] == AI_NOT_CONFIGURED_MESSAGE


def test_a_configured_workspace_keeps_the_temporary_message(settings: Settings) -> None:
    assert ai_unavailable_message() == AI_NOT_CONFIGURED_MESSAGE
    settings.gemini_api_key = "configured-test-key"
    settings.gemini_data_processing_confirmed = True
    assert "try again" in ai_unavailable_message()


def test_doctor_reports_the_missing_ai_model_first_among_providers(settings: Settings) -> None:
    init_db()
    checks = run_doctor(settings)
    names = [check.name for check in checks]
    ai = checks[names.index("AI models")]

    assert names.index("AI models") < names.index("metadata")
    assert ai.state == "off"
    assert "SIX_GEMINI_API_KEY" in ai.detail

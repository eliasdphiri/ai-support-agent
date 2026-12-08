"""API key authentication on the ticket endpoints"""

import logging

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from src.config import settings
from src.main import app

TICKET = {
    "customer_id": "cust_12345",
    "subject": "Unable to access dashboard",
    "description": "Getting 403 error when trying to log in",
}
TICKETS_URL = "/api/v1/tickets"
TICKET_URL = "/api/v1/tickets/TKT-UNKNOWN"

API_KEY = "test-key-alpha"
SECOND_API_KEY = "test-key-beta"
UNAUTHORIZED = {"detail": "Invalid or missing API key"}


@pytest.fixture
def api_keys(monkeypatch):
    """Configure two accepted API keys"""
    monkeypatch.setattr(settings, "API_KEYS", [API_KEY, SECOND_API_KEY])


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")


def auth(key):
    return {"X-API-Key": key}


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


# ============================================================================
# Keys configured
# ============================================================================

def test_valid_key_can_create_and_read_a_ticket(client, api_keys):
    created = client.post(TICKETS_URL, json=TICKET, headers=auth(API_KEY))

    assert created.status_code == 200
    fetched = client.get(f"{TICKETS_URL}/{created.json()['ticket_id']}", headers=auth(API_KEY))
    assert fetched.status_code == 200
    assert fetched.json()["subject"] == TICKET["subject"]


def test_every_configured_key_is_accepted(client, api_keys):
    for key in (API_KEY, SECOND_API_KEY):
        assert client.post(TICKETS_URL, json=TICKET, headers=auth(key)).status_code == 200


def test_missing_key_is_rejected(client, api_keys):
    for response in (client.post(TICKETS_URL, json=TICKET), client.get(TICKET_URL)):
        assert response.status_code == 401
        assert response.json() == UNAUTHORIZED
        assert response.headers["WWW-Authenticate"] == "APIKey"


@pytest.mark.parametrize("key", [
    "wrong-key",
    "",
    API_KEY[:-1],
    API_KEY + "x",
    API_KEY.upper(),
    f"{API_KEY},{SECOND_API_KEY}",
    # Header bytes outside ASCII must end in 401, not in a server error
    "clé".encode("latin-1"),
])
def test_wrong_key_is_rejected(client, api_keys, key):
    for response in (
        client.post(TICKETS_URL, json=TICKET, headers=auth(key)),
        client.get(TICKET_URL, headers=auth(key)),
    ):
        assert response.status_code == 401
        assert response.json() == UNAUTHORIZED
        assert response.headers["WWW-Authenticate"] == "APIKey"


def test_rejected_ticket_is_not_processed(client, api_keys):
    before = sample("ai_agent_tickets_escalated_total", category="general_inquiry", escalation_reason="llm_unavailable")

    assert client.post(TICKETS_URL, json=TICKET, headers=auth("wrong-key")).status_code == 401

    after = sample("ai_agent_tickets_escalated_total", category="general_inquiry", escalation_reason="llm_unavailable")
    assert after == before


def test_authentication_is_checked_before_the_payload(client, api_keys):
    assert client.post(TICKETS_URL, json={"subject": "Missing fields"}).status_code == 401
    assert client.post(TICKETS_URL, json={"subject": "Missing fields"}, headers=auth(API_KEY)).status_code == 422


def test_placeholder_entries_are_never_accepted_as_keys(client, monkeypatch):
    monkeypatch.setattr(settings, "API_KEYS", ["CHANGE_ME", API_KEY])

    assert client.get(TICKET_URL, headers=auth("CHANGE_ME")).status_code == 401
    assert client.get(TICKET_URL, headers=auth(API_KEY)).status_code == 404


def test_keys_are_required_in_production_too(client, api_keys, production):
    assert client.post(TICKETS_URL, json=TICKET).status_code == 401
    assert client.post(TICKETS_URL, json=TICKET, headers=auth(API_KEY)).status_code == 200


def test_key_is_not_logged_or_echoed(client, api_keys, caplog):
    caplog.set_level(logging.DEBUG)
    wrong_key = "wrong-key-that-must-stay-private"

    accepted = client.post(TICKETS_URL, json=TICKET, headers=auth(API_KEY))
    rejected = client.post(TICKETS_URL, json=TICKET, headers=auth(wrong_key))

    assert accepted.status_code == 200
    assert rejected.status_code == 401
    assert wrong_key not in rejected.text
    assert caplog.records, "the request log should have been captured"
    assert API_KEY not in caplog.text
    assert wrong_key not in caplog.text


def test_rejections_are_counted(client, api_keys):
    before = {
        "missing": sample("ai_agent_http_requests_rejected_total", reason="missing_api_key"),
        "invalid": sample("ai_agent_http_requests_rejected_total", reason="invalid_api_key"),
        "http": sample("ai_agent_http_requests_total", method="POST", endpoint=TICKETS_URL, status="401"),
    }

    client.post(TICKETS_URL, json=TICKET)
    client.post(TICKETS_URL, json=TICKET, headers=auth("wrong-key"))
    client.post(TICKETS_URL, json=TICKET, headers=auth(API_KEY))

    assert sample("ai_agent_http_requests_rejected_total", reason="missing_api_key") == before["missing"] + 1
    assert sample("ai_agent_http_requests_rejected_total", reason="invalid_api_key") == before["invalid"] + 1
    assert sample(
        "ai_agent_http_requests_total", method="POST", endpoint=TICKETS_URL, status="401"
    ) == before["http"] + 2


# ============================================================================
# No keys configured
# ============================================================================

@pytest.mark.parametrize("app_env", ["development", "test"])
def test_endpoints_are_open_in_development_and_test_without_keys(client, monkeypatch, app_env):
    monkeypatch.setattr(settings, "APP_ENV", app_env)

    assert client.post(TICKETS_URL, json=TICKET).status_code == 200
    assert client.get(TICKET_URL).status_code == 404
    # A key sent by the client is ignored while authentication is off
    assert client.post(TICKETS_URL, json=TICKET, headers=auth("any-value")).status_code == 200


@pytest.mark.parametrize("app_env", ["production", "staging"])
def test_endpoints_refuse_requests_outside_development_without_keys(client, monkeypatch, app_env):
    monkeypatch.setattr(settings, "APP_ENV", app_env)

    for response in (
        client.post(TICKETS_URL, json=TICKET),
        client.post(TICKETS_URL, json=TICKET, headers=auth(API_KEY)),
        client.get(TICKET_URL),
    ):
        assert response.status_code == 503
        assert "API keys are not configured" in response.json()["detail"]


def test_placeholder_keys_count_as_not_configured(client, monkeypatch, production):
    monkeypatch.setattr(settings, "API_KEYS", ["CHANGE_ME"])

    assert client.post(TICKETS_URL, json=TICKET, headers=auth("CHANGE_ME")).status_code == 503
    assert client.get("/health").json()["authentication"] == "not_configured"


# ============================================================================
# Endpoints that stay open
# ============================================================================

def test_probe_and_scrape_endpoints_need_no_key(client, api_keys, production):
    assert client.get("/").status_code == 200
    assert client.get("/health").status_code == 200
    assert client.get("/metrics").status_code == 200


def test_probe_and_scrape_endpoints_answer_in_production_without_keys(client, production):
    health = client.get("/health")

    assert health.status_code == 200
    assert health.json()["environment"] == "production"
    assert client.get("/").status_code == 200
    assert client.get("/metrics").status_code == 200


def test_health_reports_whether_authentication_is_configured(client, monkeypatch):
    without_keys = client.get("/health").json()
    monkeypatch.setattr(settings, "API_KEYS", [API_KEY])
    with_keys = client.get("/health").json()

    assert without_keys["authentication"] == "not_configured"
    assert with_keys["authentication"] == "configured"
    # Authentication is reported on its own and does not change the status
    assert with_keys["status"] == without_keys["status"] == "degraded"
    assert with_keys["checks"] == without_keys["checks"]


# ============================================================================
# Startup log and OpenAPI schema
# ============================================================================

def startup_warnings(caplog):
    """Start and stop the application, returning the warnings about API keys"""
    caplog.set_level(logging.INFO)
    with TestClient(app):
        pass
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "No API key configured" in record.getMessage()
    ]


def test_startup_warns_once_when_the_endpoints_are_open(caplog, monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "development")

    (warning,) = startup_warnings(caplog)

    assert "open to any client" in warning


def test_startup_warns_once_when_the_endpoints_are_closed(caplog, production):
    (warning,) = startup_warnings(caplog)

    assert "answer 503 until API_KEYS is set" in warning


def test_startup_does_not_warn_or_log_keys_when_configured(caplog, api_keys):
    assert startup_warnings(caplog) == []
    assert "API key authentication: 2 key(s) configured" in caplog.text
    assert API_KEY not in caplog.text
    assert SECOND_API_KEY not in caplog.text


def test_openapi_schema_declares_the_api_key_header():
    schema = app.openapi()

    (scheme_name, scheme), = schema["components"]["securitySchemes"].items()
    assert scheme["type"] == "apiKey"
    assert scheme["in"] == "header"
    assert scheme["name"] == "X-API-Key"

    secured = {
        (method, path)
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
        if operation.get("security") == [{scheme_name: []}]
    }
    assert secured == {("post", "/api/v1/tickets"), ("get", "/api/v1/tickets/{ticket_id}")}

"""Rate limiting on the ticket endpoints, with a fake clock instead of sleeping"""

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from src.config import settings
from src.main import app
from src.security import SlidingWindowRateLimiter

TICKET = {
    "customer_id": "cust_12345",
    "subject": "Unable to access dashboard",
    "description": "Getting 403 error when trying to log in",
}
TICKETS_URL = "/api/v1/tickets"
TICKET_URL = "/api/v1/tickets/TKT-UNKNOWN"

API_KEY = "test-key-alpha"
SECOND_API_KEY = "test-key-beta"


class FakeClock:
    """Monotonic clock that only moves when a test advances it"""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def limited_client(client, clock):
    """Client whose application allows 3 requests per 60 seconds, on the fake clock"""
    client.app.state.rate_limiter = SlidingWindowRateLimiter(limit=3, window_seconds=60, clock=clock)
    return client


@pytest.fixture
def api_keys(monkeypatch):
    monkeypatch.setattr(settings, "API_KEYS", [API_KEY, SECOND_API_KEY])


def auth(key):
    return {"X-API-Key": key}


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


# ============================================================================
# Limiter
# ============================================================================

def test_limiter_allows_requests_up_to_the_limit(clock):
    limiter = SlidingWindowRateLimiter(limit=3, window_seconds=60, clock=clock)

    assert [limiter.check("client") for _ in range(3)] == [None, None, None]
    assert limiter.check("client") == 60


def test_limiter_recovers_when_the_window_has_passed(clock):
    limiter = SlidingWindowRateLimiter(limit=2, window_seconds=60, clock=clock)
    limiter.check("client")
    limiter.check("client")

    clock.advance(59.5)
    assert limiter.check("client") == 1
    clock.advance(0.5)
    assert limiter.check("client") is None
    assert limiter.check("client") is None
    assert limiter.check("client") == 60


def test_limiter_window_slides_with_each_request(clock):
    limiter = SlidingWindowRateLimiter(limit=2, window_seconds=60, clock=clock)
    limiter.check("client")
    clock.advance(20)
    limiter.check("client")

    # The first request leaves the window in 40 seconds, the second 20 seconds later
    assert limiter.check("client") == 40
    clock.advance(40)
    assert limiter.check("client") is None
    assert limiter.check("client") == 20


def test_limiter_does_not_count_refused_requests(clock):
    limiter = SlidingWindowRateLimiter(limit=1, window_seconds=60, clock=clock)
    limiter.check("client")

    for _ in range(5):
        clock.advance(10)
        assert limiter.check("client") is not None
    clock.advance(10)

    assert limiter.check("client") is None


def test_limiter_counts_each_client_separately(clock):
    limiter = SlidingWindowRateLimiter(limit=1, window_seconds=60, clock=clock)

    assert limiter.check("first") is None
    assert limiter.check("first") == 60
    assert limiter.check("second") is None


def test_limiter_is_disabled_with_a_limit_of_zero(clock):
    limiter = SlidingWindowRateLimiter(limit=0, window_seconds=60, clock=clock)

    assert not limiter.enabled
    assert all(limiter.check("client") is None for _ in range(1000))


def test_limiter_forgets_idle_clients(clock):
    limiter = SlidingWindowRateLimiter(limit=5, window_seconds=60, clock=clock)
    for number in range(100):
        limiter.check(f"client-{number}")

    clock.advance(61)
    limiter.check("active")

    # Internal state is inspected here to show that memory use stays bounded
    assert set(limiter._requests) == {"active"}


# ============================================================================
# Ticket endpoints
# ============================================================================

def test_requests_over_the_limit_get_429_with_retry_after(limited_client, clock):
    for _ in range(3):
        assert limited_client.post(TICKETS_URL, json=TICKET).status_code == 200
    clock.advance(15)

    response = limited_client.post(TICKETS_URL, json=TICKET)

    assert response.status_code == 429
    assert response.json() == {"detail": "Rate limit exceeded"}
    assert response.headers["Retry-After"] == "45"


def test_requests_are_accepted_again_after_the_window(limited_client, clock):
    for _ in range(3):
        limited_client.post(TICKETS_URL, json=TICKET)
    assert limited_client.post(TICKETS_URL, json=TICKET).status_code == 429

    clock.advance(60)

    assert limited_client.post(TICKETS_URL, json=TICKET).status_code == 200


def test_ticket_routes_share_one_limit(limited_client):
    assert limited_client.post(TICKETS_URL, json=TICKET).status_code == 200
    assert limited_client.get(TICKET_URL).status_code == 404
    assert limited_client.get(TICKET_URL).status_code == 404

    assert limited_client.get(TICKET_URL).status_code == 429
    assert limited_client.post(TICKETS_URL, json=TICKET).status_code == 429


def test_limited_ticket_is_not_processed(limited_client):
    labels = dict(category="general_inquiry", escalation_reason="llm_unavailable")
    for _ in range(3):
        limited_client.post(TICKETS_URL, json=TICKET)
    before = sample("ai_agent_tickets_escalated_total", **labels)

    assert limited_client.post(TICKETS_URL, json=TICKET).status_code == 429

    assert sample("ai_agent_tickets_escalated_total", **labels) == before


def test_each_api_key_has_its_own_limit(limited_client, api_keys):
    for _ in range(3):
        assert limited_client.get(TICKET_URL, headers=auth(API_KEY)).status_code == 404

    assert limited_client.get(TICKET_URL, headers=auth(API_KEY)).status_code == 429
    assert limited_client.get(TICKET_URL, headers=auth(SECOND_API_KEY)).status_code == 404


def test_each_client_address_has_its_own_limit_when_authentication_is_off(limited_client):
    # Shares the running application and its limiter, from a different address
    other_client = TestClient(app, client=("203.0.113.7", 50000))
    for _ in range(3):
        assert limited_client.get(TICKET_URL).status_code == 404

    assert limited_client.get(TICKET_URL).status_code == 429
    assert other_client.get(TICKET_URL).status_code == 404


def test_unauthenticated_requests_do_not_use_up_the_limit(limited_client, api_keys):
    for _ in range(10):
        assert limited_client.get(TICKET_URL, headers=auth("wrong-key")).status_code == 401

    for _ in range(3):
        assert limited_client.get(TICKET_URL, headers=auth(API_KEY)).status_code == 404
    # Authentication comes first: a wrong key gets 401 even for a limited client
    assert limited_client.get(TICKET_URL, headers=auth(API_KEY)).status_code == 429
    assert limited_client.get(TICKET_URL, headers=auth("wrong-key")).status_code == 401


def test_probe_and_scrape_endpoints_are_not_limited(limited_client):
    for _ in range(3):
        limited_client.get(TICKET_URL)
    assert limited_client.get(TICKET_URL).status_code == 429

    for path in ("/", "/health", "/metrics"):
        assert all(limited_client.get(path).status_code == 200 for _ in range(5))


def test_rate_limited_requests_are_counted(limited_client):
    before = {
        "rejected": sample("ai_agent_http_requests_rejected_total", reason="rate_limited"),
        "http": sample("ai_agent_http_requests_total", method="POST", endpoint=TICKETS_URL, status="429"),
    }

    for _ in range(5):
        limited_client.post(TICKETS_URL, json=TICKET)

    assert sample("ai_agent_http_requests_rejected_total", reason="rate_limited") == before["rejected"] + 2
    assert sample(
        "ai_agent_http_requests_total", method="POST", endpoint=TICKETS_URL, status="429"
    ) == before["http"] + 2


# ============================================================================
# Settings
# ============================================================================

def test_limiter_is_built_from_the_settings(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS", 2)
    monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 30)

    with TestClient(app) as test_client:
        limiter = test_client.app.state.rate_limiter
        assert (limiter.limit, limiter.window_seconds) == (2, 30)

        assert test_client.get(TICKET_URL).status_code == 404
        assert test_client.get(TICKET_URL).status_code == 404
        response = test_client.get(TICKET_URL)

    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 30


def test_limiter_is_disabled_when_the_request_limit_is_zero(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS", 0)

    with TestClient(app) as test_client:
        assert not test_client.app.state.rate_limiter.enabled
        statuses = {test_client.get(TICKET_URL).status_code for _ in range(100)}

    assert statuses == {404}

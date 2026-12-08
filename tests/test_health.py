"""Service endpoints that must answer without any credentials"""

from src import cache
from src.database import HEALTHY, SCHEMA_MISSING, UNAVAILABLE


class FakeRedis:
    """Stands in for a configured Redis client; startup replaces it for every test"""

    def close(self):
        pass


def test_root_endpoint(client):
    response = client.get("/")

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "AI Customer Support Agent API"
    assert body["version"] == "2.4.1"
    assert body["status"] == "operational"
    # Interactive docs are disabled unless DEBUG is set
    assert body["docs"] is None


def test_health_reports_degraded_without_dependencies(client):
    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["version"] == "2.4.1"
    assert body["environment"] == "test"
    assert isinstance(body["uptime_seconds"], int)
    assert body["checks"] == {
        "database": "not_configured",
        "redis": "not_configured",
        "llm_api": "not_configured",
    }


def test_health_reports_healthy_when_all_dependencies_answer(client, monkeypatch):
    async def database_is_healthy():
        return HEALTHY

    monkeypatch.setattr(client.app.state.ticket_store, "health", database_is_healthy)
    client.app.state.redis = FakeRedis()
    monkeypatch.setattr(cache, "is_healthy", lambda redis_client: True)
    monkeypatch.setattr("src.main.settings.ANTHROPIC_API_KEY", "test-anthropic-key")

    body = client.get("/health").json()

    assert body["status"] == "healthy"
    assert body["checks"] == {"database": "healthy", "redis": "healthy", "llm_api": "configured"}


def test_health_stays_available_when_dependencies_are_down(client, monkeypatch):
    async def database_is_down():
        return UNAVAILABLE

    monkeypatch.setattr(client.app.state.ticket_store, "health", database_is_down)
    client.app.state.redis = FakeRedis()
    monkeypatch.setattr(cache, "is_healthy", lambda redis_client: False)

    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["database"] == "unavailable"
    assert body["checks"]["redis"] == "unavailable"


def test_health_reports_missing_schema(client, monkeypatch):
    async def schema_is_missing():
        return SCHEMA_MISSING

    monkeypatch.setattr(client.app.state.ticket_store, "health", schema_is_missing)

    assert client.get("/health").json()["checks"]["database"] == "schema_missing"


def test_metrics_endpoint_serves_prometheus_format(client):
    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "ai_agent_deployment_version_info" in response.text
    assert "ai_agent_llm_token_budget_hourly" in response.text


def test_unknown_route_returns_404(client):
    assert client.get("/does-not-exist").status_code == 404

"""Metrics exporter: names used by dashboards and alert rules, and instrumentation helpers"""

import asyncio
import json
import re
from types import SimpleNamespace

import pytest
import yaml
from prometheus_client import REGISTRY, generate_latest

from monitoring import metrics_exporter

METRIC_NAME = re.compile(r"\bai_agent_[a-z0-9_]+")
DASHBOARDS = [
    "monitoring/grafana-operations-dashboard.json",
    "monitoring/grafana-cost-dashboard.json",
]
ALERT_RULES = "monitoring/prometheus-alert-rules.yml"


def exported_sample_names():
    """Every sample name the exporter can emit, derived from the registered metric types"""
    names = set()
    for family in REGISTRY.collect():
        if not family.name.startswith("ai_agent_"):
            continue
        if family.type == "counter":
            names.add(f"{family.name}_total")
        elif family.type == "histogram":
            names.update(f"{family.name}{suffix}" for suffix in ("_bucket", "_sum", "_count"))
        elif family.type == "info":
            names.add(f"{family.name}_info")
        else:
            names.add(family.name)
    return names


def dashboard_expressions(path):
    dashboard = json.loads(path.read_text(encoding="utf-8"))
    expressions = []

    def walk(panels):
        for panel in panels:
            expressions.extend(target["expr"] for target in panel.get("targets", []) if "expr" in target)
            walk(panel.get("panels", []))

    walk(dashboard["panels"])
    expressions.extend(a["expr"] for a in dashboard["annotations"]["list"] if "expr" in a)
    expressions.extend(
        v["query"] for v in dashboard["templating"]["list"] if v.get("type") == "query"
    )
    return expressions


def alert_expressions(path):
    rules = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [rule["expr"] for group in rules["groups"] for rule in group["rules"]]


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.mark.parametrize("dashboard", DASHBOARDS)
def test_dashboard_metrics_are_exported(repo_root, dashboard):
    expressions = dashboard_expressions(repo_root / dashboard)
    referenced = {name for expr in expressions for name in METRIC_NAME.findall(expr)}

    assert referenced, "dashboard should query application metrics"
    assert referenced - exported_sample_names() == set()


def test_alert_rule_metrics_are_exported(repo_root):
    expressions = alert_expressions(repo_root / ALERT_RULES)
    referenced = {name for expr in expressions for name in METRIC_NAME.findall(expr)}

    assert referenced, "alert rules should query application metrics"
    assert referenced - exported_sample_names() == set()


def test_alert_rules_select_the_deployment_pods_and_scrape_job(repo_root):
    """Label matchers must agree with k8s/deployment.yaml and monitoring/prometheus.yml"""
    deployment = next(yaml.safe_load_all((repo_root / "k8s/deployment.yaml").read_text(encoding="utf-8")))
    pod_name = deployment["metadata"]["name"] + "-7d9f8b6c5-abcde"
    scrape_config = yaml.safe_load((repo_root / "monitoring/prometheus.yml").read_text(encoding="utf-8"))
    jobs = {job["job_name"] for job in scrape_config["scrape_configs"]}

    for expr in alert_expressions(repo_root / ALERT_RULES):
        for pattern in re.findall(r'pod=~"([^"]+)"', expr):
            assert re.fullmatch(pattern, pod_name), f"{pattern} does not match pod {pod_name}"
        for job in re.findall(r'job="([^"]+)"', expr):
            assert job in jobs


def test_exposition_contains_dashboard_series_after_startup():
    metrics_exporter.set_deployment_info(version="2.4.1", commit_sha="abc123", deployed_at="2025-01-01T00:00:00Z")
    metrics_exporter.set_token_budget(1000000)
    metrics_exporter.update_cost_budget_tracking()

    output = generate_latest(REGISTRY).decode("utf-8")

    assert 'ai_agent_deployment_version_info{' in output
    assert "ai_agent_llm_token_budget_hourly 1e+06" in output
    assert 'ai_agent_cost_budget_monthly{category="llm_api"}' in output
    assert "# TYPE ai_agent_llm_api_cost_dollars_total counter" in output
    assert "# TYPE ai_agent_response_duration_milliseconds histogram" in output


@pytest.mark.parametrize("provider, model, expected", [
    ("anthropic", "claude-sonnet-5-5", 1000 * 2.0 / 1e6 + 500 * 10.0 / 1e6),
    ("anthropic", "claude-sonnet-4-20250514", 1000 * 3.0 / 1e6 + 500 * 15.0 / 1e6),
    ("openai", "gpt-4", 1000 * 30.0 / 1e6 + 500 * 60.0 / 1e6),
    ("openai", "gpt-4-0613", 1000 * 30.0 / 1e6 + 500 * 60.0 / 1e6),
    # A different model family must not inherit the gpt-4 rate
    ("openai", "gpt-4-turbo", 0.0),
    ("anthropic", "unknown-model", 0.0),
    ("unknown-provider", "gpt-4", 0.0),
])
def test_calculate_llm_cost(provider, model, expected):
    assert metrics_exporter.calculate_llm_cost(provider, model, 1000, 500) == pytest.approx(expected)


def test_track_ticket_processing_counts_resolution_and_escalation():
    @metrics_exporter.track_ticket_processing
    async def handler(ticket, **kwargs):
        return ticket["result"]

    resolved_labels = dict(category="bug_report", confidence_tier="medium")
    escalated_labels = dict(category="bug_report", escalation_reason="low_confidence")
    processed_labels = dict(category="bug_report", environment="test", channel="web")
    before = (
        sample("ai_agent_tickets_processed_total", **processed_labels),
        sample("ai_agent_tickets_resolved_auto_total", **resolved_labels),
        sample("ai_agent_tickets_escalated_total", **escalated_labels),
    )

    asyncio.run(handler(
        {"channel": "web", "result": {"category": "bug_report", "auto_resolved": True, "confidence": 0.8}},
        environment="test",
    ))
    asyncio.run(handler(
        {"channel": "web", "result": {"category": "bug_report", "escalated": True, "escalation_reason": "low_confidence"}},
        environment="test",
    ))

    assert sample("ai_agent_tickets_processed_total", **processed_labels) == before[0] + 2
    assert sample("ai_agent_tickets_resolved_auto_total", **resolved_labels) == before[1] + 1
    assert sample("ai_agent_tickets_escalated_total", **escalated_labels) == before[2] + 1


def test_track_llm_call_records_tokens_cost_and_errors():
    @metrics_exporter.track_llm_call(provider="openai", model="gpt-4")
    async def call(fail=False):
        if fail:
            raise TimeoutError("simulated")
        return {"usage": {"input_tokens": 10, "output_tokens": 20}}

    labels = dict(provider="openai", model="gpt-4")
    before_cost = sample("ai_agent_llm_api_cost_dollars_total", **labels)
    before_output = sample("ai_agent_llm_tokens_total", token_type="output", **labels)
    before_errors = sample("ai_agent_llm_api_errors_total", provider="openai", error_type="TimeoutError")

    asyncio.run(call())
    with pytest.raises(TimeoutError):
        asyncio.run(call(fail=True))

    assert sample("ai_agent_llm_tokens_total", token_type="output", **labels) == before_output + 20
    assert sample("ai_agent_llm_api_cost_dollars_total", **labels) == pytest.approx(
        before_cost + 10 * 30.0 / 1e6 + 20 * 60.0 / 1e6
    )
    assert sample("ai_agent_llm_api_errors_total", provider="openai", error_type="TimeoutError") == before_errors + 1
    assert sample("ai_agent_llm_response_duration_seconds_count", **labels) >= 1


def test_track_http_request_supports_starlette_and_flask_requests():
    @metrics_exporter.track_http_request
    async def handler(request):
        return SimpleNamespace(status_code=200)

    starlette_request = SimpleNamespace(method="GET", url=SimpleNamespace(path="/starlette-style"))
    flask_request = SimpleNamespace(method="GET", path="/flask-style")
    before = [
        sample("ai_agent_http_requests_total", method="GET", endpoint=path, status="200")
        for path in ("/starlette-style", "/flask-style")
    ]

    asyncio.run(handler(starlette_request))
    asyncio.run(handler(flask_request))

    after = [
        sample("ai_agent_http_requests_total", method="GET", endpoint=path, status="200")
        for path in ("/starlette-style", "/flask-style")
    ]
    assert after == [before[0] + 1, before[1] + 1]


def test_queue_and_connection_pool_gauges():
    class FakeRedis:
        def llen(self, key):
            return {"queue:high": 3, "queue:medium": 5, "queue:low": 8}[key]

    class FakePool:
        def checkedout(self):
            return 4

        def checkedin(self):
            return 6

        def size(self):
            return 20

    metrics_exporter.update_queue_metrics(FakeRedis())
    metrics_exporter.update_db_connection_metrics(FakePool(), max_connections=60)

    assert sample("ai_agent_queue_depth", priority="high") == 3
    assert sample("ai_agent_queue_depth", priority="low") == 8
    assert sample("ai_agent_db_connections_active") == 4
    assert sample("ai_agent_db_connections_idle") == 6
    assert sample("ai_agent_db_connections_max") == 60


def test_standalone_flask_exporter_serves_metrics():
    flask_client = metrics_exporter.create_metrics_app().test_client()

    assert flask_client.get("/health").status_code == 200
    response = flask_client.get("/metrics")
    assert response.status_code == 200
    assert b"ai_agent_tickets_processed_total" in response.data

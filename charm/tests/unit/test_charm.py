"""State transition tests for the charm (ops.testing).

Each test describes the state Juju would present to the charm, runs one event
and checks the state the charm leaves behind: Pebble plan, unit status, opened
ports, relation data. No Juju controller, cluster or workload is needed.
"""

import json

import ops
import pytest
from ops import testing

import workload
from charm import CONTAINER_NAME, HEALTH_CHECK_NAME, SERVICE_NAME

BLOCKED_WITHOUT_KEYS = testing.BlockedStatus(
    "Set api-keys: tickets are refused without an API key"
)
ACTIVE_WITHOUT_LLM = testing.ActiveStatus("No LLM credentials: tickets are escalated")


def service_environment(state: testing.State) -> dict[str, str]:
    return state.get_container(CONTAINER_NAME).plan.services[SERVICE_NAME].environment


def api_keys_secret(keys: str = "key-one,key-two", **kwargs) -> testing.Secret:
    return testing.Secret({"keys": keys}, **kwargs)


# ============================================================================
# Pebble layer
# ============================================================================


def test_pebble_ready_starts_the_service_with_the_default_configuration(ctx, container):
    state_out = ctx.run(ctx.on.pebble_ready(container), testing.State(containers={container}))

    container_out = state_out.get_container(CONTAINER_NAME)
    service = container_out.plan.services[SERVICE_NAME]
    assert service.command == workload.COMMAND
    assert service.startup == "enabled"
    assert service.environment == {
        "APP_ENV": "production",
        "LOG_LEVEL": "INFO",
        "API_HOST": "0.0.0.0",
        "API_PORT": "8000",
        "RATE_LIMIT_REQUESTS": "60",
        "RATE_LIMIT_WINDOW_SECONDS": "60",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    assert container_out.service_statuses[SERVICE_NAME] == ops.pebble.ServiceStatus.ACTIVE


def test_layer_has_a_health_check_that_restarts_the_service(ctx, container):
    state_out = ctx.run(ctx.on.pebble_ready(container), testing.State(containers={container}))

    plan = state_out.get_container(CONTAINER_NAME).plan
    check = plan.checks[HEALTH_CHECK_NAME]
    assert check.http == {"url": "http://localhost:8000/health"}
    assert check.level == ops.pebble.CheckLevel.READY
    assert check.threshold == 3
    assert plan.services[SERVICE_NAME].on_check_failure == {HEALTH_CHECK_NAME: "restart"}


def test_configuration_is_passed_to_the_service(ctx, container):
    state_in = testing.State(
        containers={container},
        config={
            "app-env": "staging",
            "log-level": "debug",
            "rate-limit-requests": 0,
            "rate-limit-window-seconds": 30,
        },
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    environment = service_environment(state_out)
    assert environment["APP_ENV"] == "staging"
    assert environment["LOG_LEVEL"] == "DEBUG"
    assert environment["RATE_LIMIT_REQUESTS"] == "0"
    assert environment["RATE_LIMIT_WINDOW_SECONDS"] == "30"


def test_port_is_opened_and_workload_version_is_set(ctx, container):
    state_out = ctx.run(ctx.on.pebble_ready(container), testing.State(containers={container}))

    assert state_out.opened_ports == {testing.TCPPort(8000)}
    assert state_out.workload_version == "2.4.1"


def test_workload_version_is_left_unset_when_the_service_does_not_answer(
    ctx, container, monkeypatch
):
    monkeypatch.setattr(workload, "wait_for_health", lambda: None)

    state_out = ctx.run(ctx.on.pebble_ready(container), testing.State(containers={container}))

    assert state_out.workload_version == ""


# ============================================================================
# API keys and status
# ============================================================================


def test_blocked_without_api_keys_in_production(ctx, container):
    state_out = ctx.run(ctx.on.pebble_ready(container), testing.State(containers={container}))

    assert state_out.unit_status == BLOCKED_WITHOUT_KEYS
    # The service still runs: /health and /metrics answer, tickets get 503.
    assert "API_KEYS" not in service_environment(state_out)


@pytest.mark.parametrize("app_env", ["development", "test", "Development"])
def test_active_without_api_keys_in_open_access_environments(ctx, container, app_env):
    state_in = testing.State(containers={container}, config={"app-env": app_env})

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == ACTIVE_WITHOUT_LLM


def test_api_keys_secret_is_passed_to_the_service(ctx, container):
    secret = api_keys_secret(" key-one, key-two ,")
    state_in = testing.State(
        containers={container}, secrets={secret}, config={"api-keys": secret.id}
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert service_environment(state_out)["API_KEYS"] == "key-one,key-two"
    assert state_out.unit_status == ACTIVE_WITHOUT_LLM


def test_blocked_when_the_api_keys_secret_holds_no_key(ctx, container):
    secret = api_keys_secret(" , ")
    state_in = testing.State(
        containers={container}, secrets={secret}, config={"api-keys": secret.id}
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == BLOCKED_WITHOUT_KEYS


def test_secret_changed_applies_the_latest_revision(ctx, container):
    secret = testing.Secret({"keys": "old-key"}, latest_content={"keys": "new-key"})
    state_in = testing.State(
        containers={container}, secrets={secret}, config={"api-keys": secret.id}
    )

    state_out = ctx.run(ctx.on.secret_changed(secret), state_in)

    assert service_environment(state_out)["API_KEYS"] == "new-key"


def test_removing_the_api_keys_removes_them_from_the_service(ctx, container):
    secret = api_keys_secret()
    with_keys = ctx.run(
        ctx.on.config_changed(),
        testing.State(containers={container}, secrets={secret}, config={"api-keys": secret.id}),
    )
    assert "API_KEYS" in service_environment(with_keys)

    without_keys = ctx.run(
        ctx.on.config_changed(),
        testing.State(containers={with_keys.get_container(CONTAINER_NAME)}),
    )

    assert "API_KEYS" not in service_environment(without_keys)
    assert without_keys.unit_status == BLOCKED_WITHOUT_KEYS


# ============================================================================
# LLM credentials
# ============================================================================


def test_llm_credentials_are_passed_to_the_service(ctx, container):
    keys = api_keys_secret()
    llm = testing.Secret({"anthropic-api-key": "anthropic-test", "openai-api-key": "openai-test"})
    state_in = testing.State(
        containers={container},
        secrets={keys, llm},
        config={"api-keys": keys.id, "llm-credentials": llm.id},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    environment = service_environment(state_out)
    assert environment["ANTHROPIC_API_KEY"] == "anthropic-test"
    assert environment["OPENAI_API_KEY"] == "openai-test"
    assert state_out.unit_status == testing.ActiveStatus()


def test_one_llm_provider_is_enough(ctx, container):
    keys = api_keys_secret()
    llm = testing.Secret({"openai-api-key": "openai-test"})
    state_in = testing.State(
        containers={container},
        secrets={keys, llm},
        config={"api-keys": keys.id, "llm-credentials": llm.id},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    environment = service_environment(state_out)
    assert environment["OPENAI_API_KEY"] == "openai-test"
    assert "ANTHROPIC_API_KEY" not in environment
    assert state_out.unit_status == testing.ActiveStatus()


# ============================================================================
# Configuration that cannot be applied
# ============================================================================


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"app-env": " "}, "app-env must not be empty"),
        (
            {"log-level": "LOUD"},
            "log-level must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL",
        ),
        ({"rate-limit-requests": -1}, "rate-limit-requests must be 0 or more"),
        ({"rate-limit-window-seconds": 0}, "rate-limit-window-seconds must be 1 or more"),
    ],
)
def test_invalid_configuration_blocks_and_leaves_the_plan_alone(
    ctx, container, rock_layer, config, message
):
    state_in = testing.State(containers={container}, config=config)

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.BlockedStatus(message)
    assert state_out.get_container(CONTAINER_NAME).plan == ops.pebble.Plan(rock_layer.to_dict())


def test_blocked_when_the_secret_is_not_granted(ctx, container):
    # The option points to a secret the unit cannot read: it is not in the state.
    state_in = testing.State(
        containers={container}, config={"api-keys": "secret:cqlmqevmp25c7613a5vg"}
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.BlockedStatus(
        "Cannot read the api-keys secret: run juju grant-secret"
    )


def test_blocked_when_the_api_keys_secret_has_no_keys_field(ctx, container):
    secret = testing.Secret({"api-key": "wrong-field-name"})
    state_in = testing.State(
        containers={container}, secrets={secret}, config={"api-keys": secret.id}
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.BlockedStatus(
        'The api-keys secret needs a "keys" field'
    )


def test_blocked_when_the_llm_secret_has_no_known_field(ctx, container):
    keys = api_keys_secret()
    llm = testing.Secret({"token": "wrong-field-name"})
    state_in = testing.State(
        containers={container},
        secrets={keys, llm},
        config={"api-keys": keys.id, "llm-credentials": llm.id},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.BlockedStatus(
        "The llm-credentials secret needs anthropic-api-key or openai-api-key"
    )


# ============================================================================
# Workload state
# ============================================================================


def test_maintenance_while_pebble_is_not_reachable(ctx):
    container = testing.Container(name=CONTAINER_NAME, can_connect=False)
    state_in = testing.State(containers={container}, config={"app-env": "development"})

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.MaintenanceStatus(
        "Waiting for Pebble in the workload container"
    )


def test_maintenance_while_the_service_is_not_running(ctx, container):
    started = ctx.run(
        ctx.on.config_changed(),
        testing.State(containers={container}, config={"app-env": "development"}),
    )
    stopped = testing.Container(
        name=CONTAINER_NAME,
        can_connect=True,
        layers=started.get_container(CONTAINER_NAME).layers,
        service_statuses={SERVICE_NAME: ops.pebble.ServiceStatus.INACTIVE},
    )

    state_out = ctx.run(
        ctx.on.update_status(),
        testing.State(containers={stopped}, config={"app-env": "development"}),
    )

    assert state_out.unit_status == testing.MaintenanceStatus("Waiting for the service to start")


@pytest.mark.parametrize(
    ("check_status", "failures", "event_name", "expected"),
    [
        (
            ops.pebble.CheckStatus.DOWN,
            3,
            "pebble_check_failed",
            testing.MaintenanceStatus("Health check on /health is failing"),
        ),
        (ops.pebble.CheckStatus.UP, 0, "pebble_check_recovered", ACTIVE_WITHOUT_LLM),
    ],
)
def test_status_follows_the_health_check(
    ctx, container, check_status, failures, event_name, expected
):
    started = ctx.run(
        ctx.on.config_changed(),
        testing.State(containers={container}, config={"app-env": "development"}),
    )
    started_container = started.get_container(CONTAINER_NAME)
    check = started_container.plan.checks[HEALTH_CHECK_NAME]
    check_info = testing.CheckInfo(
        HEALTH_CHECK_NAME,
        status=check_status,
        failures=failures,
        level=check.level,
        threshold=check.threshold,
    )
    checked = testing.Container(
        name=CONTAINER_NAME,
        can_connect=True,
        layers=started_container.layers,
        service_statuses=started_container.service_statuses,
        check_infos={check_info},
    )

    event = getattr(ctx.on, event_name)(checked, info=check_info)
    state_out = ctx.run(
        event, testing.State(containers={checked}, config={"app-env": "development"})
    )

    assert state_out.unit_status == expected


# ============================================================================
# Observability
# ============================================================================


def test_metrics_endpoint_relation_publishes_the_scrape_job(ctx, container):
    relation = testing.Relation(endpoint="metrics-endpoint", interface="prometheus_scrape")
    state_in = testing.State(containers={container}, relations={relation}, leader=True)

    state_out = ctx.run(ctx.on.relation_joined(relation), state_in)

    relation_out = state_out.get_relation(relation.id)
    scrape_jobs = json.loads(relation_out.local_app_data["scrape_jobs"])
    assert scrape_jobs == [
        {"metrics_path": "/metrics", "static_configs": [{"targets": ["*:8000"]}]}
    ]
    scrape_metadata = json.loads(relation_out.local_app_data["scrape_metadata"])
    assert scrape_metadata["application"] == "ai-support-agent-k8s"
    # Prometheus replaces the "*" target with the address each unit publishes.
    assert relation_out.local_unit_data["prometheus_scrape_unit_address"]

"""Deploy the charm and the rock on Kubernetes and check the service answers.

Needs a Juju controller on Kubernetes (see concierge.yaml), the packed charm
and the rock pushed to a registry the cluster can pull from. The tests run in
order against one model: deploy, configure the API keys, call the service.
"""

import json
import pathlib
import urllib.error
import urllib.request

import jubilant
import pytest
import yaml

METADATA = yaml.safe_load(pathlib.Path("charmcraft.yaml").read_text(encoding="utf-8"))
APP = METADATA["name"]
UNIT = f"{APP}/0"
IMAGE_RESOURCE = "ai-support-agent-image"
PORT = 8000

TICKET = {
    "customer_id": "cust_12345",
    "subject": "Unable to access dashboard",
    "description": "Getting 403 error when trying to log in",
}


def unit_url(juju: jubilant.Juju, path: str) -> str:
    """Return the URL of a path on the unit (the pod address is reachable from the node)."""
    address = juju.status().apps[APP].units[UNIT].address
    return f"http://{address}:{PORT}{path}"


def post_ticket(juju: jubilant.Juju, headers: dict[str, str]) -> int:
    """Send a ticket and return the HTTP status code."""
    request = urllib.request.Request(  # noqa: S310
        unit_url(juju, "/api/v1/tickets"),
        data=json.dumps(TICKET).encode(),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status
    except urllib.error.HTTPError as error:
        error.close()
        return error.code


@pytest.mark.juju_setup
def test_deploy_is_blocked_until_api_keys_are_set(
    charm: pathlib.Path, rock_image: str, juju: jubilant.Juju
):
    juju.deploy(charm, app=APP, resources={IMAGE_RESOURCE: rock_image})

    status = juju.wait(
        lambda status: jubilant.all_blocked(status, APP),
        error=jubilant.any_error,
        timeout=10 * 60,
    )

    unit = status.apps[APP].units[UNIT]
    assert unit.workload_status.message == "Set api-keys: tickets are refused without an API key"


@pytest.mark.juju_setup
def test_active_once_the_api_keys_secret_is_granted(
    charm: pathlib.Path, juju: jubilant.Juju, api_key: str
):
    secret_uri = juju.add_secret("agent-api-keys", {"keys": api_key})
    juju.grant_secret(secret_uri, APP)
    juju.config(APP, {"api-keys": secret_uri})

    juju.wait(
        lambda status: jubilant.all_active(status, APP),
        error=jubilant.any_error,
        timeout=5 * 60,
    )


def test_health_endpoint_answers(charm: pathlib.Path, juju: jubilant.Juju):
    with urllib.request.urlopen(unit_url(juju, "/health"), timeout=30) as response:  # noqa: S310
        assert response.status == 200
        health = json.loads(response.read())

    assert health["status"] in ("healthy", "degraded")
    assert health["environment"] == "production"
    assert health["authentication"] == "configured"
    # The charm reports the version the workload answers with.
    assert juju.status().apps[APP].version == health["version"]


def test_metrics_endpoint_answers(charm: pathlib.Path, juju: jubilant.Juju):
    with urllib.request.urlopen(unit_url(juju, "/metrics"), timeout=30) as response:  # noqa: S310
        assert response.status == 200
        assert b"ai_agent_" in response.read()


def test_ticket_endpoint_requires_the_api_key(
    charm: pathlib.Path, juju: jubilant.Juju, api_key: str
):
    assert post_ticket(juju, {}) == 401
    assert post_ticket(juju, {"X-API-Key": "not-the-key"}) == 401
    assert post_ticket(juju, {"X-API-Key": api_key}) == 200

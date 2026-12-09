"""The charm, the rock and the application must agree with each other.

The charm replaces the Pebble service of the rock, so the command, user,
working directory and health check it uses have to match rockcraft.yaml, and
the environment variables it sets have to be settings the application reads.
"""

import pathlib
import re

import yaml
from ops import testing

import workload
from charm import CONTAINER_NAME, HEALTH_CHECK_NAME, SERVICE_NAME

CHARM_ROOT = pathlib.Path(__file__).resolve().parents[2]
REPO_ROOT = CHARM_ROOT.parent

# Read by the Python interpreter, not by the application
INTERPRETER_VARIABLES = {"PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE"}


def application_settings() -> set[str]:
    """Names of the settings declared in src/config.py of the application."""
    source = (REPO_ROOT / "src" / "config.py").read_text(encoding="utf-8")
    return set(re.findall(r"^    ([A-Z][A-Z0-9_]*): .*= Field\(", source, flags=re.MULTILINE))


def test_service_matches_the_rock(rockcraft):
    assert SERVICE_NAME in rockcraft["services"]
    service = rockcraft["services"][SERVICE_NAME]
    assert workload.COMMAND == service["command"]
    assert workload.USER == service["user"] == rockcraft["run-user"]
    assert workload.WORKING_DIR == service["working-dir"]


def test_health_check_matches_the_rock(rockcraft):
    assert workload.HEALTH_URL == rockcraft["checks"][HEALTH_CHECK_NAME]["http"]["url"]


def test_container_is_declared_with_an_image_resource():
    charmcraft = yaml.safe_load((CHARM_ROOT / "charmcraft.yaml").read_text(encoding="utf-8"))

    resource = charmcraft["containers"][CONTAINER_NAME]["resource"]
    assert charmcraft["resources"][resource]["type"] == "oci-image"


def test_environment_variables_are_application_settings(ctx, container):
    keys = testing.Secret({"keys": "key-one"})
    llm = testing.Secret({"anthropic-api-key": "a", "openai-api-key": "b"})
    state_in = testing.State(
        containers={container},
        secrets={keys, llm},
        config={"api-keys": keys.id, "llm-credentials": llm.id},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    environment = state_out.get_container(CONTAINER_NAME).plan.services[SERVICE_NAME].environment
    settings = application_settings()
    assert len(settings) > 20
    assert set(environment) - INTERPRETER_VARIABLES <= settings
    assert {"API_KEYS", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"} <= set(environment)

import pathlib

import ops
import pytest
import yaml
from ops import testing

import workload
from charm import CONTAINER_NAME, AISupportAgentCharm

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


@pytest.fixture(scope="session")
def rockcraft() -> dict:
    """Return the rock definition at the root of the repository."""
    return yaml.safe_load((REPO_ROOT / "rockcraft.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def rock_layer(rockcraft) -> ops.pebble.Layer:
    """Return the Pebble layer the rock ships with, before the charm adds its own."""
    return ops.pebble.Layer({"services": rockcraft["services"], "checks": rockcraft["checks"]})


@pytest.fixture
def ctx() -> testing.Context:
    return testing.Context(AISupportAgentCharm)


@pytest.fixture
def container(rock_layer) -> testing.Container:
    return testing.Container(name=CONTAINER_NAME, can_connect=True, layers={"rock": rock_layer})


@pytest.fixture(autouse=True)
def health(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Provide the answer of the workload on /health, without a running workload.

    Tests that need an unreachable service replace workload.wait_for_health
    themselves.
    """
    document = {"status": "degraded", "version": "2.4.1"}
    monkeypatch.setattr(workload, "wait_for_health", lambda: document)
    return document

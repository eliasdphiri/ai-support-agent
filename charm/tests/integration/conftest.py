"""Fixtures for the integration tests.

pytest-jubilant adds the module-scoped `juju` fixture, which creates a
temporary Juju model for each test module and destroys it afterwards.
"""

import os
import pathlib
import secrets

import pytest


@pytest.fixture(scope="session")
def charm() -> pathlib.Path:
    """Return the path of the packed charm (CHARM_PATH, or the one in this directory)."""
    charm = os.environ.get("CHARM_PATH")
    if not charm:
        charms = list(pathlib.Path().glob("*.charm"))
        assert charms, f"No .charm file in {pathlib.Path().absolute()}: run charmcraft pack"
        assert len(charms) == 1, f"More than one .charm file found: {charms}"
        charm = charms[0]
    path = pathlib.Path(charm).resolve()
    assert path.is_file(), f"{path} is not a file"
    return path


@pytest.fixture(scope="session")
def rock_image() -> str:
    """Return the image reference of the rock, in a registry the cluster pulls from."""
    image = os.environ.get("ROCK_IMAGE")
    assert image, "Set ROCK_IMAGE, for example localhost:32000/ai-support-agent:ci"
    return image


@pytest.fixture(scope="session")
def api_key() -> str:
    """Return an API key generated for this test run."""
    return secrets.token_hex(24)

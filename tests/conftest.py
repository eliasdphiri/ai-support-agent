"""
Shared test configuration.

The suite runs without network access or credentials. Environment variables
are pinned before the application is imported so that a developer's local
.env file or shell environment cannot change the outcome (environment
variables take priority over .env).
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

_TEST_ENVIRONMENT = {
    "APP_ENV": "test",
    "DEBUG": "false",
    "LOG_LEVEL": "WARNING",
    # No external service is configured
    "ANTHROPIC_API_KEY": "",
    "OPENAI_API_KEY": "",
    "PINECONE_API_KEY": "",
    "DATABASE_URL": "",
    "REDIS_URL": "",
    # No API key is configured: the ticket endpoints are open in the test
    # environment. Tests of authentication set their own keys.
    "API_KEYS": "",
    "RATE_LIMIT_REQUESTS": "60",
    "RATE_LIMIT_WINDOW_SECONDS": "60",
    # Port 0 lets the operating system pick a free port for the metrics server
    "METRICS_ENABLED": "true",
    "PROMETHEUS_PORT": "0",
    "AI_CONFIDENCE_THRESHOLD": "0.75",
    "LLM_PRIMARY_PROVIDER": "anthropic",
    "LLM_FALLBACK_PROVIDER": "openai",
}
os.environ.update(_TEST_ENVIRONMENT)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.main import app  # noqa: E402


@pytest.fixture
def client():
    """HTTP client with the application lifespan (startup and shutdown) applied"""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT

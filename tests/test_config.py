"""Configuration loading and validation"""

import pytest
from pydantic import ValidationError

from src.config import Settings, is_placeholder

CREDENTIAL_VARIABLES = [
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "PINECONE_API_KEY",
    "DATABASE_URL",
    "REDIS_URL",
    "SECRET_KEY",
    "JWT_SECRET_KEY",
    "API_KEYS",
]


def load_settings(monkeypatch, **environment) -> Settings:
    """Build Settings from the given variables only, ignoring any .env file"""
    for name in CREDENTIAL_VARIABLES + ["CORS_ORIGINS", "LOG_LEVEL", "LLM_EFFORT"]:
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)


def test_settings_load_without_any_credentials(monkeypatch):
    settings = load_settings(monkeypatch)

    assert settings.APP_VERSION == "2.4.1"
    assert settings.API_PORT == 8000
    assert settings.ANTHROPIC_API_KEY is None
    assert settings.DATABASE_URL is None
    assert not settings.llm_configured
    assert not settings.database_configured
    assert not settings.redis_configured
    assert not settings.pinecone_configured
    assert not settings.auth_configured


def test_defaults_match_documented_values(monkeypatch):
    for name in ["API_WORKERS", "LLM_PRIMARY_MODEL", "LLM_MAX_TOKENS", "PROMETHEUS_PORT"]:
        monkeypatch.delenv(name, raising=False)
    settings = load_settings(monkeypatch)

    assert settings.API_WORKERS == 1
    assert settings.PROMETHEUS_PORT == 9090
    assert settings.LLM_PRIMARY_PROVIDER == "anthropic"
    assert settings.LLM_FALLBACK_PROVIDER == "openai"
    assert settings.CORS_ORIGINS == ["http://localhost:3000"]


def test_credentials_enable_integrations(monkeypatch):
    settings = load_settings(
        monkeypatch,
        ANTHROPIC_API_KEY="test-anthropic-key",
        DATABASE_URL="postgresql://ai_agent:local_dev_password@localhost:5432/ai_support_db",
        REDIS_URL="redis://localhost:6379/0",
    )

    assert settings.anthropic_configured
    assert not settings.openai_configured
    assert settings.llm_configured
    assert settings.database_configured
    assert settings.redis_configured


@pytest.mark.parametrize("value", [
    None,
    "",
    "   ",
    "CHANGE_ME",
    "sk-ant-CHANGE_ME",
    "sk-CHANGE_ME",
    "xxxxx",
    "sk-ant-xxxxx",
    "postgresql://ai_agent:CHANGE_ME@postgres-service:5432/ai_support_db",
    "postgresql://ai_agent:your_password@localhost:5432/ai_support_db",
])
def test_placeholder_values_are_not_configured(value):
    assert is_placeholder(value)


def test_placeholder_credentials_leave_integrations_disabled(monkeypatch):
    settings = load_settings(
        monkeypatch,
        ANTHROPIC_API_KEY="sk-ant-CHANGE_ME",
        OPENAI_API_KEY="sk-xxxxx",
        DATABASE_URL="postgresql://ai_agent:CHANGE_ME@postgres-service:5432/ai_support_db",
        REDIS_URL="redis://:CHANGE_ME@redis-service:6379/0",
    )

    assert not settings.llm_configured
    assert not settings.database_configured
    assert not settings.redis_configured


def test_empty_environment_values_are_treated_as_missing(monkeypatch):
    settings = load_settings(monkeypatch, ANTHROPIC_API_KEY="", DATABASE_URL="", LLM_EFFORT="")

    assert settings.ANTHROPIC_API_KEY is None
    assert settings.DATABASE_URL is None
    assert settings.LLM_EFFORT is None


@pytest.mark.parametrize("raw, expected", [
    ("https://a.example.com", ["https://a.example.com"]),
    ("https://a.example.com, https://b.example.com", ["https://a.example.com", "https://b.example.com"]),
    ('["https://a.example.com", "https://b.example.com"]', ["https://a.example.com", "https://b.example.com"]),
])
def test_cors_origins_parsing(monkeypatch, raw, expected):
    settings = load_settings(monkeypatch, CORS_ORIGINS=raw)

    assert settings.CORS_ORIGINS == expected


def test_log_level_is_normalised_and_validated(monkeypatch):
    assert load_settings(monkeypatch, LOG_LEVEL="debug").LOG_LEVEL == "DEBUG"

    with pytest.raises(ValidationError):
        load_settings(monkeypatch, LOG_LEVEL="verbose")


def test_confidence_threshold_must_be_between_zero_and_one(monkeypatch):
    monkeypatch.setenv("AI_CONFIDENCE_THRESHOLD", "1.5")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_unknown_environment_file_keys_are_ignored(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_PASSWORD=local_dev_password\nAPP_NAME=Custom Name\n", encoding="utf-8")
    monkeypatch.delenv("APP_NAME", raising=False)

    settings = Settings(_env_file=env_file)

    assert settings.APP_NAME == "Custom Name"


@pytest.mark.parametrize("raw, expected", [
    ("test-key-alpha", ["test-key-alpha"]),
    ("test-key-alpha, test-key-beta", ["test-key-alpha", "test-key-beta"]),
    ("test-key-alpha,,test-key-beta,", ["test-key-alpha", "test-key-beta"]),
    ('["test-key-alpha", "test-key-beta"]', ["test-key-alpha", "test-key-beta"]),
    ("", []),
    ("  ", []),
])
def test_api_keys_parsing(monkeypatch, raw, expected):
    settings = load_settings(monkeypatch, API_KEYS=raw)

    assert settings.API_KEYS == expected
    assert settings.accepted_api_keys == expected
    assert settings.auth_configured == bool(expected)


def test_placeholder_api_keys_are_not_accepted(monkeypatch):
    settings = load_settings(monkeypatch, API_KEYS="CHANGE_ME, test-key-alpha, xxxxx")

    assert settings.accepted_api_keys == ["test-key-alpha"]
    assert settings.auth_configured

    assert not load_settings(monkeypatch, API_KEYS="CHANGE_ME").auth_configured


def test_env_example_api_key_is_a_placeholder(monkeypatch, repo_root):
    monkeypatch.delenv("API_KEYS", raising=False)

    settings = Settings(_env_file=repo_root / ".env.example")

    assert settings.API_KEYS == ["CHANGE_ME"]
    assert not settings.auth_configured


@pytest.mark.parametrize("app_env, expected", [
    ("development", True),
    ("test", True),
    ("Development", True),
    ("production", False),
    ("staging", False),
    ("", False),
])
def test_open_access_is_limited_to_development_and_test(monkeypatch, app_env, expected):
    settings = load_settings(monkeypatch, APP_ENV=app_env)

    assert settings.open_access_allowed is expected


def test_rate_limit_defaults_and_validation(monkeypatch):
    for name in ["RATE_LIMIT_REQUESTS", "RATE_LIMIT_WINDOW_SECONDS"]:
        monkeypatch.delenv(name, raising=False)
    settings = load_settings(monkeypatch)

    assert settings.RATE_LIMIT_REQUESTS == 60
    assert settings.RATE_LIMIT_WINDOW_SECONDS == 60
    # 0 is a valid value for the request count: it disables the limiter
    assert load_settings(monkeypatch, RATE_LIMIT_REQUESTS="0").RATE_LIMIT_REQUESTS == 0

    with pytest.raises(ValidationError):
        load_settings(monkeypatch, RATE_LIMIT_REQUESTS="-1")
    with pytest.raises(ValidationError):
        load_settings(monkeypatch, RATE_LIMIT_WINDOW_SECONDS="0")

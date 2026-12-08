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

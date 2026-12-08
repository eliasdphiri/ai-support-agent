"""
Application Configuration
==========================

Centralized configuration management using Pydantic Settings.
Loads configuration from environment variables.

Credentials for external services (LLM providers, PostgreSQL, Redis, Pinecone)
are optional. When a credential is missing, or still holds a placeholder such
as CHANGE_ME, the matching integration is treated as not configured and the
service keeps running in a degraded mode (see the *_configured properties).

API keys for the ticket endpoints follow the same convention, with one
difference: outside the development and test environments, missing keys close
the ticket endpoints instead of leaving them open (see open_access_allowed).
"""

import json
from typing import List, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from typing_extensions import Annotated

# Markers that identify a value copied from a template without being filled in
_PLACEHOLDER_MARKERS = ("CHANGE_ME", "YOUR_PASSWORD", "YOUR_API_KEY")

# Environments where the ticket endpoints stay open when no API key is set
_OPEN_ACCESS_ENVIRONMENTS = ("development", "test")


def is_placeholder(value: Optional[str]) -> bool:
    """Return True when a credential is empty or still a template placeholder"""
    if value is None or not value.strip():
        return True
    upper = value.upper()
    if any(marker in upper for marker in _PLACEHOLDER_MARKERS):
        return True
    # Values such as "xxxxx", "sk-xxxxx" or "sk-ant-xxxxx"
    stripped = upper.replace("SK-ANT-", "").replace("SK-", "")
    return set(stripped) <= {"X"}


class Settings(BaseSettings):
    """Application settings loaded from environment variables"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # ========================================================================
    # Application Settings
    # ========================================================================
    APP_ENV: str = Field(default="development")
    APP_NAME: str = Field(default="AI Customer Support Agent")
    APP_VERSION: str = Field(default="2.4.1")
    LOG_LEVEL: str = Field(default="INFO")
    DEBUG: bool = Field(default=False)

    # ========================================================================
    # API Settings
    # ========================================================================
    API_HOST: str = Field(default="0.0.0.0")
    API_PORT: int = Field(default=8000)
    # One worker per container: Prometheus metrics live in process memory, so
    # several workers behind one port would each report partial counters.
    # Scale with replicas (see k8s/deployment.yaml) instead.
    API_WORKERS: int = Field(default=1)

    # CORS Settings (comma separated list or JSON array)
    CORS_ORIGINS: Annotated[List[str], NoDecode] = Field(
        default=["http://localhost:3000"]
    )

    # ========================================================================
    # LLM Configuration
    # ========================================================================
    ANTHROPIC_API_KEY: Optional[str] = Field(default=None)
    OPENAI_API_KEY: Optional[str] = Field(default=None)

    LLM_PRIMARY_PROVIDER: str = Field(default="anthropic")
    LLM_PRIMARY_MODEL: str = Field(default="claude-sonnet-5-5")
    LLM_FALLBACK_PROVIDER: str = Field(default="openai")
    LLM_FALLBACK_MODEL: str = Field(default="gpt-4")
    # Sampling temperature. Applied to the OpenAI provider only: the Anthropic
    # Messages API no longer accepts sampling parameters.
    LLM_TEMPERATURE: float = Field(default=0.3)
    # Reasoning effort for the Anthropic provider (low, medium, high, xhigh,
    # max). Leave empty to use the model default.
    LLM_EFFORT: Optional[str] = Field(default="low")
    LLM_MAX_TOKENS: int = Field(default=4096)
    LLM_TIMEOUT_SECONDS: int = Field(default=30)

    # ========================================================================
    # Vector Database Configuration
    # ========================================================================
    PINECONE_API_KEY: Optional[str] = Field(default=None)
    PINECONE_ENVIRONMENT: str = Field(default="us-west1-gcp")
    PINECONE_INDEX_NAME: str = Field(default="support-knowledge")
    PINECONE_DIMENSION: int = Field(default=1536)

    # ========================================================================
    # Database Configuration
    # ========================================================================
    DATABASE_URL: Optional[str] = Field(default=None)
    DATABASE_POOL_SIZE: int = Field(default=20)
    DATABASE_MAX_OVERFLOW: int = Field(default=40)
    DATABASE_POOL_TIMEOUT: int = Field(default=30)
    DATABASE_POOL_RECYCLE: int = Field(default=3600)

    # ========================================================================
    # Redis Configuration
    # ========================================================================
    REDIS_URL: Optional[str] = Field(default=None)
    REDIS_CACHE_TTL: int = Field(default=3600)
    REDIS_MAX_CONNECTIONS: int = Field(default=50)

    # ========================================================================
    # Security Configuration
    # ========================================================================
    SECRET_KEY: Optional[str] = Field(default=None)
    JWT_SECRET_KEY: Optional[str] = Field(default=None)
    JWT_ALGORITHM: str = Field(default="HS256")
    JWT_EXPIRATION_HOURS: int = Field(default=24)

    # Keys accepted in the X-API-Key header on the ticket endpoints
    # (comma separated list or JSON array)
    API_KEYS: Annotated[List[str], NoDecode] = Field(default=[])
    # Requests each client may send to the ticket endpoints per window.
    # 0 disables the limit. Counted per process (see src/security.py).
    RATE_LIMIT_REQUESTS: int = Field(default=60, ge=0)
    RATE_LIMIT_WINDOW_SECONDS: int = Field(default=60, ge=1)

    # ========================================================================
    # Monitoring Configuration
    # ========================================================================
    PROMETHEUS_PORT: int = Field(default=9090)
    METRICS_ENABLED: bool = Field(default=True)
    TRACING_ENABLED: bool = Field(default=True)

    # ========================================================================
    # Business Logic Configuration
    # ========================================================================
    AI_CONFIDENCE_THRESHOLD: float = Field(default=0.75)
    AI_AUTO_RESOLVE_THRESHOLD: float = Field(default=0.85)
    ESCALATION_CONFIDENCE_THRESHOLD: float = Field(default=0.60)

    # ========================================================================
    # Cost Management
    # ========================================================================
    COST_TRACKING_ENABLED: bool = Field(default=True)
    MONTHLY_BUDGET_USD: float = Field(default=2500)
    DAILY_BUDGET_USD: float = Field(default=100)
    HOURLY_TOKEN_BUDGET: int = Field(default=1000000)

    # ========================================================================
    # Validators
    # ========================================================================

    @field_validator("CORS_ORIGINS", "API_KEYS", mode="before")
    @classmethod
    def parse_string_list(cls, v):
        """Parse a list setting from a comma separated string, JSON array or list"""
        if isinstance(v, str):
            text = v.strip()
            if text.startswith("["):
                return json.loads(text)
            return [item.strip() for item in text.split(",") if item.strip()]
        return v

    @field_validator("LOG_LEVEL")
    @classmethod
    def validate_log_level(cls, v):
        """Validate log level"""
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        if v.upper() not in valid_levels:
            raise ValueError(f"Log level must be one of {valid_levels}")
        return v.upper()

    @field_validator(
        "AI_CONFIDENCE_THRESHOLD",
        "AI_AUTO_RESOLVE_THRESHOLD",
        "ESCALATION_CONFIDENCE_THRESHOLD",
    )
    @classmethod
    def validate_confidence_threshold(cls, v):
        """Validate confidence thresholds are between 0 and 1"""
        if not 0 <= v <= 1:
            raise ValueError("Confidence threshold must be between 0 and 1")
        return v

    @field_validator(
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "PINECONE_API_KEY",
        "DATABASE_URL",
        "REDIS_URL",
        "SECRET_KEY",
        "JWT_SECRET_KEY",
        "LLM_EFFORT",
        mode="before",
    )
    @classmethod
    def empty_string_to_none(cls, v):
        """Treat empty values (for example an unset docker-compose variable) as missing"""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    # ========================================================================
    # Integration Availability
    # ========================================================================

    @property
    def anthropic_configured(self) -> bool:
        """True when a real Anthropic API key is present"""
        return not is_placeholder(self.ANTHROPIC_API_KEY)

    @property
    def openai_configured(self) -> bool:
        """True when a real OpenAI API key is present"""
        return not is_placeholder(self.OPENAI_API_KEY)

    @property
    def llm_configured(self) -> bool:
        """True when at least one LLM provider can be called"""
        return self.anthropic_configured or self.openai_configured

    @property
    def database_configured(self) -> bool:
        """True when a real PostgreSQL connection URL is present"""
        return not is_placeholder(self.DATABASE_URL)

    @property
    def redis_configured(self) -> bool:
        """True when a real Redis connection URL is present"""
        return not is_placeholder(self.REDIS_URL)

    @property
    def pinecone_configured(self) -> bool:
        """True when a real Pinecone API key is present"""
        return not is_placeholder(self.PINECONE_API_KEY)

    @property
    def accepted_api_keys(self) -> List[str]:
        """API keys clients may use, with empty and placeholder entries left out"""
        return [key for key in self.API_KEYS if not is_placeholder(key)]

    @property
    def auth_configured(self) -> bool:
        """True when at least one real API key is present"""
        return bool(self.accepted_api_keys)

    @property
    def open_access_allowed(self) -> bool:
        """
        True in the development and test environments, where the ticket
        endpoints stay open when no API key is set. Any other APP_ENV refuses
        requests until API_KEYS is configured.
        """
        return self.APP_ENV.strip().lower() in _OPEN_ACCESS_ENVIRONMENTS


# Global settings instance
settings = Settings()

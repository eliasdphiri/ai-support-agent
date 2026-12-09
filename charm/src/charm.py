#!/usr/bin/env python3
"""Kubernetes charm for the AI Customer Support Agent.

The charm is written in the holistic style: every event that can change the
desired state (Pebble ready, configuration changed, secret changed) runs the
same reconcile step, which rebuilds the Pebble layer from the current
configuration and asks Pebble to apply it. The unit status is computed after
every event from what the charm can observe, not stored.
"""

import dataclasses
import logging

import ops
from charms.prometheus_k8s.v0.prometheus_scrape import MetricsEndpointProvider

import workload

logger = logging.getLogger(__name__)

CONTAINER_NAME = "ai-support-agent"
SERVICE_NAME = "ai-support-agent"
LAYER_LABEL = "ai-support-agent"
HEALTH_CHECK_NAME = "health"
METRICS_RELATION_NAME = "metrics-endpoint"

# Values of app-env for which the service accepts tickets without an API key
# (see open_access_allowed in src/config.py of the application).
OPEN_ACCESS_ENVIRONMENTS = ("development", "test")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

# Field of the api-keys secret, and fields of the llm-credentials secret with
# the environment variable each one is passed to the service as.
API_KEYS_FIELD = "keys"
LLM_CREDENTIAL_FIELDS = {
    "anthropic-api-key": "ANTHROPIC_API_KEY",
    "openai-api-key": "OPENAI_API_KEY",
}


class ConfigError(ValueError):
    """The configuration, or a secret it points to, cannot be used."""


@dataclasses.dataclass(frozen=True, kw_only=True)
class AgentConfig:
    """Configuration options of the charm (see config in charmcraft.yaml)."""

    app_env: str = "production"
    log_level: str = "INFO"
    api_keys: ops.Secret | None = None
    llm_credentials: ops.Secret | None = None
    rate_limit_requests: int = 60
    rate_limit_window_seconds: int = 60

    def __post_init__(self):
        """Validate the options that the service would reject at start-up."""
        if not self.app_env.strip():
            raise ConfigError("app-env must not be empty")
        if self.log_level.upper() not in LOG_LEVELS:
            raise ConfigError(f"log-level must be one of {', '.join(LOG_LEVELS)}")
        if self.rate_limit_requests < 0:
            raise ConfigError("rate-limit-requests must be 0 or more")
        if self.rate_limit_window_seconds < 1:
            raise ConfigError("rate-limit-window-seconds must be 1 or more")

    @property
    def open_access(self) -> bool:
        """True when the service accepts tickets without an API key."""
        return self.app_env.strip().lower() in OPEN_ACCESS_ENVIRONMENTS


@dataclasses.dataclass(frozen=True, kw_only=True)
class DesiredState:
    """What the workload should run with, resolved from config and secrets."""

    config: AgentConfig
    api_keys: tuple[str, ...]
    llm_environment: dict[str, str]

    @property
    def environment(self) -> dict[str, str]:
        """Environment variables of the service (names from src/config.py)."""
        environment = {
            "APP_ENV": self.config.app_env.strip(),
            "LOG_LEVEL": self.config.log_level.upper(),
            "API_HOST": "0.0.0.0",  # noqa: S104
            "API_PORT": str(workload.PORT),
            "RATE_LIMIT_REQUESTS": str(self.config.rate_limit_requests),
            "RATE_LIMIT_WINDOW_SECONDS": str(self.config.rate_limit_window_seconds),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if self.api_keys:
            environment["API_KEYS"] = ",".join(self.api_keys)
        environment.update(self.llm_environment)
        return environment


class AISupportAgentCharm(ops.CharmBase):
    """Operate the AI Customer Support Agent in a Kubernetes pod."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        self.container = self.unit.get_container(CONTAINER_NAME)

        framework.observe(self.on[CONTAINER_NAME].pebble_ready, self._on_reconcile)
        framework.observe(self.on.config_changed, self._on_reconcile)
        framework.observe(self.on.secret_changed, self._on_reconcile)
        framework.observe(self.on[CONTAINER_NAME].pebble_check_failed, self._on_check_failed)
        framework.observe(self.on[CONTAINER_NAME].pebble_check_recovered, self._on_check_recovered)
        framework.observe(self.on.collect_unit_status, self._on_collect_status)

        # Offer /metrics to Prometheus (Canonical Observability Stack). The
        # library fills in the address of each unit for the "*" target.
        self.metrics_endpoint = MetricsEndpointProvider(
            self,
            relation_name=METRICS_RELATION_NAME,
            jobs=[
                {
                    "metrics_path": workload.METRICS_PATH,
                    "static_configs": [{"targets": [f"*:{workload.PORT}"]}],
                }
            ],
        )

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _on_reconcile(self, _: ops.EventBase) -> None:
        self._reconcile()

    def _on_check_failed(self, event: ops.PebbleCheckFailedEvent) -> None:
        # Pebble restarts the service itself (on-check-failure in the layer).
        # The status is updated by _on_collect_status after this handler.
        if event.info.name == HEALTH_CHECK_NAME:
            logger.warning("health check is failing; Pebble restarts the service")

    def _on_check_recovered(self, event: ops.PebbleCheckRecoveredEvent) -> None:
        if event.info.name == HEALTH_CHECK_NAME:
            logger.info("health check recovered")

    def _on_collect_status(self, event: ops.CollectStatusEvent) -> None:
        """Report the unit status. Juju shows the most severe status added."""
        try:
            desired = self._desired_state()
        except ConfigError as error:
            event.add_status(ops.BlockedStatus(str(error)))
            return
        if not desired.api_keys and not desired.config.open_access:
            event.add_status(
                ops.BlockedStatus("Set api-keys: tickets are refused without an API key")
            )

        try:
            service = self.container.get_services(SERVICE_NAME).get(SERVICE_NAME)
            check = self.container.get_checks(HEALTH_CHECK_NAME).get(HEALTH_CHECK_NAME)
        except (ops.pebble.APIError, ops.pebble.ConnectionError, ops.ModelError):
            event.add_status(ops.MaintenanceStatus("Waiting for Pebble in the workload container"))
            return
        if service is None or not service.is_running():
            event.add_status(ops.MaintenanceStatus("Waiting for the service to start"))
        elif check is not None and check.status == ops.pebble.CheckStatus.DOWN:
            event.add_status(ops.MaintenanceStatus("Health check on /health is failing"))

        if desired.llm_environment:
            event.add_status(ops.ActiveStatus())
        else:
            event.add_status(ops.ActiveStatus("No LLM credentials: tickets are escalated"))

    # ------------------------------------------------------------------
    # Desired state
    # ------------------------------------------------------------------

    def _desired_state(self) -> DesiredState:
        """Resolve the configuration and the secrets it points to.

        Raises:
            ConfigError: if an option is invalid or a secret cannot be used.
        """
        config = self.load_config(AgentConfig)

        api_keys: tuple[str, ...] = ()
        if config.api_keys is not None:
            content = self._secret_content(config.api_keys, "api-keys")
            if API_KEYS_FIELD not in content:
                raise ConfigError(f'The api-keys secret needs a "{API_KEYS_FIELD}" field')
            api_keys = tuple(
                key.strip() for key in content[API_KEYS_FIELD].split(",") if key.strip()
            )

        llm_environment: dict[str, str] = {}
        if config.llm_credentials is not None:
            content = self._secret_content(config.llm_credentials, "llm-credentials")
            llm_environment = {
                variable: content[field].strip()
                for field, variable in LLM_CREDENTIAL_FIELDS.items()
                if content.get(field, "").strip()
            }
            if not llm_environment:
                fields = " or ".join(LLM_CREDENTIAL_FIELDS)
                raise ConfigError(f"The llm-credentials secret needs {fields}")

        return DesiredState(config=config, api_keys=api_keys, llm_environment=llm_environment)

    def _secret_content(self, secret: ops.Secret, option: str) -> dict[str, str]:
        """Return the latest revision of a user secret set in a config option."""
        try:
            # refresh=True moves this unit to the latest revision, so a
            # "juju update-secret" takes effect on the next secret-changed.
            return secret.get_content(refresh=True)
        except ops.ModelError as error:
            # Raised when the secret does not exist or was not granted
            # (ops.SecretNotFoundError is a ModelError).
            logger.error("cannot read the secret set in %s: %s", option, error)
            raise ConfigError(f"Cannot read the {option} secret: run juju grant-secret") from error

    # ------------------------------------------------------------------
    # Workload
    # ------------------------------------------------------------------

    def _reconcile(self) -> None:
        """Make the workload match the configuration."""
        self.unit.set_ports(workload.PORT)
        try:
            desired = self._desired_state()
        except ConfigError as error:
            # Keep the running service as it is; the status tells the operator.
            logger.error("configuration cannot be applied: %s", error)
            return
        try:
            self.container.add_layer(
                LAYER_LABEL, self._pebble_layer(desired.environment), combine=True
            )
            self.container.replan()
        except (ops.pebble.APIError, ops.pebble.ConnectionError) as error:
            logger.info("Pebble is not ready yet, the layer is applied later: %s", error)
            return

        health = workload.wait_for_health()
        if health is None:
            logger.warning("the service did not answer on /health after the replan")
            return
        self.unit.set_workload_version(str(health.get("version", "")))

    def _pebble_layer(self, environment: dict[str, str]) -> ops.pebble.Layer:
        """Pebble layer with the service and its health check.

        The service uses "override: replace" and is defined in full, so that a
        variable removed from the configuration is also removed from the
        service: with "merge", Pebble would keep it from the previous layer.
        """
        layer: ops.pebble.LayerDict = {
            "summary": "AI Customer Support Agent",
            "description": "Service and health check managed by the charm",
            "services": {
                SERVICE_NAME: {
                    "override": "replace",
                    "summary": "AI Customer Support Agent API",
                    "command": workload.COMMAND,
                    "startup": "enabled",
                    "user": workload.USER,
                    "working-dir": workload.WORKING_DIR,
                    "environment": environment,
                    "on-check-failure": {HEALTH_CHECK_NAME: "restart"},
                }
            },
            "checks": {
                HEALTH_CHECK_NAME: {
                    "override": "replace",
                    # "ready" feeds the Kubernetes readiness probe. Restarts
                    # are left to Pebble through on-check-failure.
                    "level": "ready",
                    "period": "10s",
                    "timeout": "3s",
                    "threshold": 3,
                    "http": {"url": workload.HEALTH_URL},
                }
            },
        }
        return ops.pebble.Layer(layer)


if __name__ == "__main__":  # pragma: nocover
    ops.main(AISupportAgentCharm)

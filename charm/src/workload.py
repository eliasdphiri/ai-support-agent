"""Facts about the workload container and a small client for its health endpoint.

The command, user and working directory must match the service defined in
rockcraft.yaml at the root of the repository (tests/unit/test_rock.py checks
that they do).
"""

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

# Port the API listens on (API_PORT in src/config.py). /health and /metrics
# are served on the same port.
PORT = 8000
COMMAND = "/bin/python3 -m src.main"
USER = "_daemon_"
WORKING_DIR = "/app"
HEALTH_URL = f"http://localhost:{PORT}/health"
METRICS_PATH = "/metrics"


def get_health(timeout: float = 3.0) -> dict[str, Any]:
    """Return the JSON document served by the workload on /health.

    The charm container shares the pod network with the workload container,
    so the service is reachable on localhost.

    Raises:
        OSError: if the service cannot be reached or answers with an error.
        ValueError: if the answer is not a JSON object.
    """
    with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as response:  # noqa: S310
        document = json.loads(response.read())
    if not isinstance(document, dict):
        raise ValueError(f"unexpected answer from {HEALTH_URL}: {document!r}")
    return document


def wait_for_health(attempts: int = 15, delay: float = 2.0) -> dict[str, Any] | None:
    """Poll /health until the service answers, or return None after the last attempt."""
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        try:
            return get_health()
        except urllib.error.HTTPError as error:
            error.close()
            logger.debug("health endpoint answered %s", error.code)
        except (OSError, ValueError) as error:
            logger.debug("health endpoint not available yet: %s", error)
    return None

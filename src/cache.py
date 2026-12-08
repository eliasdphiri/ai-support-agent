"""
Redis Client
============

Creates the Redis client used for health checks and queue depth metrics
(lists queue:high, queue:medium and queue:low, read by
monitoring.metrics_exporter.update_queue_metrics).

Redis is optional: without REDIS_URL no client is created.
"""

import logging
from typing import Optional

import redis

from src.config import settings

logger = logging.getLogger(__name__)

_SOCKET_TIMEOUT_SECONDS = 2


def create_redis_client() -> Optional[redis.Redis]:
    """
    Build a Redis client, or return None when REDIS_URL is not configured.
    The client connects lazily, so Redis being down does not block startup.
    """
    if not settings.redis_configured:
        logger.warning("REDIS_URL is not configured: queue depth metrics are disabled")
        return None

    try:
        return redis.Redis.from_url(
            settings.REDIS_URL,
            max_connections=settings.REDIS_MAX_CONNECTIONS,
            socket_connect_timeout=_SOCKET_TIMEOUT_SECONDS,
            socket_timeout=_SOCKET_TIMEOUT_SECONDS,
            decode_responses=True,
        )
    except Exception as exc:
        # An unparseable URL must not stop the service from starting
        logger.error(f"REDIS_URL could not be used ({type(exc).__name__}): Redis disabled")
        return None


def is_healthy(client: redis.Redis) -> bool:
    """Return True when Redis answers a PING (blocking, run it in a worker thread)"""
    try:
        return bool(client.ping())
    except redis.RedisError:
        return False

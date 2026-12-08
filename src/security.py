"""
API Access Control
==================

API key authentication and rate limiting for the ticket endpoints.

Clients send one of the keys from API_KEYS in the X-API-Key header. When no
key is configured, the endpoints stay open in the development and test
environments and answer 503 in every other one, so a deployment is never
open by accident.

The rate limiter is a sliding window kept in process memory, so every worker
or replica counts on its own. A limit shared by all of them needs a common
store such as Redis.
"""

import hashlib
import hmac
import math
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional

from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import APIKeyHeader

from monitoring.metrics_exporter import record_rejected_request
from src.config import settings

API_KEY_HEADER = "X-API-Key"

# Declares the scheme in the OpenAPI schema. auto_error is off so that a
# missing key is handled by require_api_key together with a wrong one.
api_key_header = APIKeyHeader(
    name=API_KEY_HEADER,
    description="One of the keys configured in API_KEYS",
    auto_error=False,
)


# ============================================================================
# Rate Limiter
# ============================================================================

class SlidingWindowRateLimiter:
    """
    Allows each client at most `limit` requests in any span of
    `window_seconds`. A limit of 0 disables the limiter.

    The clock is injectable so that tests can move time forward without
    sleeping.
    """

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        # Times of the accepted requests of each client, oldest first
        self._requests: Dict[str, Deque[float]] = {}
        self._next_cleanup = clock() + window_seconds

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def check(self, client: str) -> Optional[int]:
        """
        Record one request for the client.

        Returns None when the request is allowed. When the client is over
        the limit the request is not recorded and the return value is the
        number of whole seconds until the next one can be accepted.
        """
        if not self.enabled:
            return None

        with self._lock:
            now = self._clock()
            self._forget_idle_clients(now)

            requests = self._requests.setdefault(client, deque())
            while requests and requests[0] <= now - self.window_seconds:
                requests.popleft()

            if len(requests) < self.limit:
                requests.append(now)
                return None
            return max(1, math.ceil(requests[0] + self.window_seconds - now))

    def _forget_idle_clients(self, now: float) -> None:
        """Once per window, drop clients with no request left inside it, to bound memory"""
        if now < self._next_cleanup:
            return
        oldest_kept = now - self.window_seconds
        self._requests = {
            client: requests
            for client, requests in self._requests.items()
            if requests and requests[-1] > oldest_kept
        }
        self._next_cleanup = now + self.window_seconds


# ============================================================================
# Request Dependencies
# ============================================================================

def _count_rejection(reason: str) -> None:
    """Count a rejected request in the metrics"""
    if settings.METRICS_ENABLED:
        record_rejected_request(reason)


def _is_accepted(api_key: str, accepted_keys: List[str]) -> bool:
    """
    Compare the presented key with every accepted key in constant time.
    Keys are compared as bytes: compare_digest refuses non-ASCII text.
    """
    presented = api_key.encode("utf-8")
    matched = False
    for accepted in accepted_keys:
        if hmac.compare_digest(presented, accepted.encode("utf-8")):
            matched = True
    return matched


async def require_api_key(
    request: Request,
    api_key: Optional[str] = Security(api_key_header),
) -> str:
    """
    Authenticate a request to the ticket endpoints.

    Returns the identity the rate limiter counts against: a digest of the
    API key, or the client address when the endpoints are open. The key
    itself is never logged, stored or echoed back.
    """
    accepted_keys = settings.accepted_api_keys

    if not accepted_keys:
        if settings.open_access_allowed:
            host = request.client.host if request.client else "unknown"
            return f"ip:{host}"
        raise HTTPException(
            status_code=503,
            detail="API keys are not configured: set API_KEYS to enable the ticket endpoints",
        )

    if api_key and _is_accepted(api_key, accepted_keys):
        return "key:" + hashlib.sha256(api_key.encode("utf-8")).hexdigest()

    _count_rejection("invalid_api_key" if api_key else "missing_api_key")
    raise HTTPException(
        status_code=401,
        detail="Invalid or missing API key",
        headers={"WWW-Authenticate": "APIKey"},
    )


async def enforce_rate_limit(
    request: Request,
    client: str = Depends(require_api_key),
) -> None:
    """Refuse the request with 429 when the authenticated client is over its limit"""
    retry_after = request.app.state.rate_limiter.check(client)
    if retry_after is None:
        return

    _count_rejection("rate_limited")
    raise HTTPException(
        status_code=429,
        detail="Rate limit exceeded",
        headers={"Retry-After": str(retry_after)},
    )

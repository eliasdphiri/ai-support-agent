"""
AI Customer Support Agent - Main Application
=============================================

FastAPI application entry point for the AI Customer Support Agent.
Provides REST API endpoints for ticket processing, health checks, and metrics.

External services (LLM providers, PostgreSQL, Redis) are optional. Without
them the service still starts: tickets are escalated instead of answered by
the LLM and are kept in process memory instead of the database. The /health
endpoint reports the state of each dependency.

The ticket endpoints require an API key and are rate limited (src/security.py).
The root, /health and /metrics endpoints stay open for probes and scrapers.

Author: Elias Dan Phiri - Senior Cloud & AI Automation Consultant
GitHub: https://github.com/eliasdphiri
Version: 2.4.1
"""

import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncGenerator

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest, start_http_server
from starlette.responses import Response

# Import configurations and dependencies
from src.config import settings
from src.utils.logging import setup_logging

from monitoring.metrics_exporter import (
    record_http_request,
    set_deployment_info,
    set_token_budget,
    update_db_connection_metrics,
    update_queue_metrics,
)
from src import cache
from src.core.agent import process_ticket
from src.database import (
    HEALTHY,
    NOT_CONFIGURED,
    UNAVAILABLE,
    PostgresTicketStore,
    TicketStoreError,
    create_ticket_store,
)
from src.schemas import TicketCreate
from src.security import SlidingWindowRateLimiter, enforce_rate_limit, require_api_key
from src.services import llm

# Setup logging
setup_logging(settings.LOG_LEVEL)
logger = logging.getLogger(__name__)

# Seconds between refreshes of the connection pool and queue depth gauges
GAUGE_REFRESH_SECONDS = 30

# Health state of a dependency that is set up but not probed on each check
CONFIGURED = "configured"

# Probe and scrape endpoints are left out of the HTTP request counter
UNTRACKED_PATHS = {"/health", "/metrics"}

# Applied to every ticket route: API key authentication, then rate limiting
TICKET_ROUTE_GUARDS = [Depends(require_api_key), Depends(enforce_rate_limit)]


# ============================================================================
# Background Tasks
# ============================================================================

async def refresh_gauges(app: FastAPI) -> None:
    """Periodically update database pool and queue depth gauges"""
    max_connections = settings.DATABASE_POOL_SIZE + settings.DATABASE_MAX_OVERFLOW
    while True:
        store = app.state.ticket_store
        if isinstance(store, PostgresTicketStore):
            update_db_connection_metrics(store.engine.pool, max_connections=max_connections)
        if app.state.redis is not None:
            await asyncio.to_thread(update_queue_metrics, app.state.redis)
        await asyncio.sleep(GAUGE_REFRESH_SECONDS)


def start_metrics_server():
    """
    Serve Prometheus metrics on PROMETHEUS_PORT (scraped by Prometheus).
    Returns the (server, thread) pair, or None when the port is not available.
    The same metrics stay available on the API port at /metrics.
    """
    try:
        return start_http_server(settings.PROMETHEUS_PORT)
    except OSError as exc:
        logger.warning(f"Metrics port {settings.PROMETHEUS_PORT} not available: {exc}")
        return None


# ============================================================================
# Lifespan Context Manager
# ============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator:
    """
    Application lifespan manager.
    Handles startup and shutdown events.
    """
    # Startup
    logger.info("=" * 80)
    logger.info("AI Customer Support Agent - Starting")
    logger.info(f"Environment: {settings.APP_ENV}")
    logger.info(f"Version: {settings.APP_VERSION}")
    logger.info("=" * 80)

    app.state.started_at = time.monotonic()

    # Initialize ticket storage (PostgreSQL, or in-memory when not configured)
    logger.info("Initializing ticket storage...")
    app.state.ticket_store = create_ticket_store()
    logger.info(f"Ticket storage backend: {app.state.ticket_store.backend}")

    # Initialize Redis connection (optional)
    logger.info("Initializing Redis connection...")
    app.state.redis = cache.create_redis_client()

    # Report LLM provider configuration
    providers = [f"{provider}/{model}" for provider, model in llm.provider_chain()]
    if providers:
        logger.info(f"LLM providers: {', '.join(providers)}")
    else:
        logger.warning("No LLM API key configured: tickets will be escalated to human agents")

    # Report access control for the ticket endpoints (keys are never logged)
    if settings.auth_configured:
        logger.info(f"API key authentication: {len(settings.accepted_api_keys)} key(s) configured")
    elif settings.open_access_allowed:
        logger.warning("No API key configured: ticket endpoints are open to any client")
    else:
        logger.warning("No API key configured: ticket endpoints answer 503 until API_KEYS is set")

    # Rate limiter for the ticket endpoints (kept in process memory)
    app.state.rate_limiter = SlidingWindowRateLimiter(
        limit=settings.RATE_LIMIT_REQUESTS,
        window_seconds=settings.RATE_LIMIT_WINDOW_SECONDS,
    )
    if app.state.rate_limiter.enabled:
        logger.info(
            f"Rate limit: {settings.RATE_LIMIT_REQUESTS} requests per "
            f"{settings.RATE_LIMIT_WINDOW_SECONDS} seconds per client"
        )
    else:
        logger.info("Rate limit: disabled")

    # Metrics
    metrics_server = None
    if settings.METRICS_ENABLED:
        set_deployment_info(
            version=settings.APP_VERSION,
            commit_sha=os.getenv("VCS_REF", "unknown"),
            deployed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        set_token_budget(settings.HOURLY_TOKEN_BUDGET)
        metrics_server = start_metrics_server()
    gauge_task = asyncio.create_task(refresh_gauges(app))

    logger.info("[OK] Application startup complete")

    yield

    # Shutdown
    logger.info("AI Customer Support Agent - Shutting down")

    gauge_task.cancel()
    try:
        await gauge_task
    except asyncio.CancelledError:
        pass

    if metrics_server is not None:
        server, thread = metrics_server
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    # Close connections
    await llm.close_clients()
    app.state.ticket_store.close()
    if app.state.redis is not None:
        app.state.redis.close()

    logger.info("[OK] Application shutdown complete")


# ============================================================================
# FastAPI Application
# ============================================================================

app = FastAPI(
    title="AI Customer Support Agent API",
    description="Production-grade AI agent for automating customer support operations",
    version=settings.APP_VERSION,
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
    lifespan=lifespan,
)


# ============================================================================
# Middleware
# ============================================================================

# CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Gzip Compression
app.add_middleware(GZipMiddleware, minimum_size=1000)


def count_request(request: Request, status_code: int) -> None:
    """Record the request in the HTTP request counter"""
    if not settings.METRICS_ENABLED or request.url.path in UNTRACKED_PATHS:
        return
    # Label by route template, not by raw path, to keep label cardinality bounded
    route = request.scope.get("route")
    endpoint = getattr(route, "path", None) or "unmatched"
    record_http_request(method=request.method, endpoint=endpoint, status=status_code)


# Request Logging Middleware
@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Log all incoming requests and count them for the HTTP metrics"""
    logger.info(f"{request.method} {request.url.path}")
    try:
        response = await call_next(request)
    except Exception:
        count_request(request, 500)
        raise
    count_request(request, response.status_code)
    logger.info(f"{request.method} {request.url.path} - {response.status_code}")
    return response


# ============================================================================
# Exception Handlers
# ============================================================================

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Global exception handler"""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={
            "error": "Internal server error",
            "message": str(exc) if settings.DEBUG else "An unexpected error occurred",
        },
    )


# ============================================================================
# Core API Routes
# ============================================================================

@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "name": "AI Customer Support Agent API",
        "version": settings.APP_VERSION,
        "status": "operational",
        # Interactive docs are only served when DEBUG is enabled
        "docs": app.docs_url,
    }


@app.get("/health")
async def health_check(request: Request):
    """
    Health check endpoint for Kubernetes liveness/readiness probes.

    Always answers 200 while the process is serving requests. The status is
    "healthy" when every dependency is available and "degraded" when one is
    missing or down; the service keeps working in degraded mode.

    "authentication" tells whether API keys are set for the ticket endpoints.
    It is reported next to the dependency checks and does not affect the status.
    """
    # Check database connection
    db_status = await request.app.state.ticket_store.health()

    # Check Redis connection
    redis_client = request.app.state.redis
    if redis_client is None:
        redis_status = NOT_CONFIGURED
    elif await asyncio.to_thread(cache.is_healthy, redis_client):
        redis_status = HEALTHY
    else:
        redis_status = UNAVAILABLE

    # Check LLM API configuration (the provider itself is not called here)
    llm_status = CONFIGURED if settings.llm_configured else NOT_CONFIGURED

    checks = {
        "database": db_status,
        "redis": redis_status,
        "llm_api": llm_status,
    }
    healthy = all(status in (HEALTHY, CONFIGURED) for status in checks.values())

    return {
        "status": "healthy" if healthy else "degraded",
        "version": settings.APP_VERSION,
        "environment": settings.APP_ENV,
        "uptime_seconds": int(time.monotonic() - request.app.state.started_at),
        "authentication": CONFIGURED if settings.auth_configured else NOT_CONFIGURED,
        "checks": checks,
    }


@app.get("/metrics")
async def metrics():
    """
    Prometheus metrics endpoint.
    Exposes application and business metrics in Prometheus format.
    """
    if not settings.METRICS_ENABLED:
        raise HTTPException(status_code=404, detail="Metrics are disabled")
    return Response(
        content=generate_latest(REGISTRY),
        media_type=CONTENT_TYPE_LATEST,
    )


# ============================================================================
# Ticket API Endpoints
# ============================================================================

@app.post("/api/v1/tickets", dependencies=TICKET_ROUTE_GUARDS)
async def create_ticket(payload: TicketCreate, request: Request):
    """
    Create a new support ticket.

    This endpoint accepts ticket data, classifies it, and either:
    1. Auto-resolves with AI if confidence >= AI_CONFIDENCE_THRESHOLD
    2. Escalates to human agent if needed

    Returns the ticket ID and initial response.
    """
    ticket = payload.model_dump()
    ticket_id = f"TKT-{uuid.uuid4().hex[:12].upper()}"
    created_at = datetime.now(timezone.utc).replace(tzinfo=None)

    started = time.perf_counter()
    result = await process_ticket(ticket, environment=settings.APP_ENV)
    response_time_ms = int((time.perf_counter() - started) * 1000)

    resolved = result["auto_resolved"]
    record = {
        **ticket,
        **result,
        "ticket_id": ticket_id,
        "status": "resolved" if resolved else "open",
        "created_at": created_at,
        "resolved_at": datetime.now(timezone.utc).replace(tzinfo=None) if resolved else None,
        "response_time_ms": response_time_ms,
    }

    try:
        await request.app.state.ticket_store.save(record)
    except TicketStoreError as exc:
        logger.error(f"Ticket {ticket_id} could not be stored: {exc}")
        raise HTTPException(status_code=503, detail="Ticket storage is unavailable")

    return {
        "ticket_id": ticket_id,
        "status": record["status"],
        "category": result["category"],
        "confidence": result["confidence"],
        "auto_resolved": resolved,
        "escalated": result["escalated"],
        "escalation_reason": result["escalation_reason"],
        "response": result["response"],
        "message": (
            "Ticket resolved automatically"
            if resolved
            else "Ticket received and escalated to a human agent"
        ),
    }


@app.get("/api/v1/tickets/{ticket_id}", dependencies=TICKET_ROUTE_GUARDS)
async def get_ticket(ticket_id: str, request: Request):
    """
    Retrieve ticket details by ID.
    """
    try:
        ticket = await request.app.state.ticket_store.get(ticket_id)
    except TicketStoreError as exc:
        logger.error(f"Ticket {ticket_id} could not be loaded: {exc}")
        raise HTTPException(status_code=503, detail="Ticket storage is unavailable")

    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket


# ============================================================================
# Application Entry Point
# ============================================================================

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "src.main:app",
        host=settings.API_HOST,
        port=settings.API_PORT,
        reload=settings.DEBUG,
        workers=1 if settings.DEBUG else settings.API_WORKERS,
        log_level=settings.LOG_LEVEL.lower(),
    )

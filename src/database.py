"""
Ticket Storage
==============

Persists tickets in PostgreSQL using the schema created by scripts/init_db.py
(tables tickets, ticket_responses, escalations, api_costs).

When DATABASE_URL is not configured the service falls back to an in-memory
store so that it can run without a database. The in-memory store is local to
one process and is lost on restart; it is meant for local development only.
"""

import asyncio
import logging
from collections import OrderedDict
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError

from src.config import settings

logger = logging.getLogger(__name__)

# Health states reported by the stores
HEALTHY = "healthy"
UNAVAILABLE = "unavailable"
SCHEMA_MISSING = "schema_missing"
NOT_CONFIGURED = "not_configured"

_CONNECT_TIMEOUT_SECONDS = 5
_IN_MEMORY_MAX_TICKETS = 10000


class TicketStoreError(Exception):
    """The ticket store could not complete the operation"""


def make_engine_url(database_url: str):
    """Parse the URL and pin the psycopg2 driver listed in requirements.txt"""
    url = make_url(database_url)
    if url.drivername in ("postgresql", "postgres"):
        url = url.set(drivername="postgresql+psycopg2")
    return url


def _isoformat(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


# ============================================================================
# In-Memory Store (no database configured)
# ============================================================================

class InMemoryTicketStore:
    """Process-local ticket store used when DATABASE_URL is not configured"""

    backend = "memory"

    def __init__(self, max_tickets: int = _IN_MEMORY_MAX_TICKETS):
        self._tickets: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._max_tickets = max_tickets

    async def save(self, record: Dict[str, Any]) -> None:
        self._tickets[record["ticket_id"]] = _public_view(record)
        while len(self._tickets) > self._max_tickets:
            self._tickets.popitem(last=False)

    async def get(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        return self._tickets.get(ticket_id)

    async def health(self) -> str:
        return NOT_CONFIGURED

    def close(self) -> None:
        self._tickets.clear()


def _public_view(record: Dict[str, Any]) -> Dict[str, Any]:
    """Shape a ticket record the way GET /api/v1/tickets/{ticket_id} returns it"""
    return {
        "ticket_id": record["ticket_id"],
        "customer_id": record["customer_id"],
        "subject": record["subject"],
        "description": record["description"],
        "priority": record["priority"],
        "channel": record["channel"],
        "category": record["category"],
        "status": record["status"],
        "confidence": record["confidence"],
        "response": record["response"],
        "escalated": record["escalated"],
        "escalation_reason": record["escalation_reason"],
        "created_at": _isoformat(record["created_at"]),
        "resolved_at": _isoformat(record["resolved_at"]),
    }


# ============================================================================
# PostgreSQL Store
# ============================================================================

_INSERT_TICKET = text("""
    INSERT INTO tickets (ticket_id, customer_id, category, subject, description,
                         priority, status, channel, created_at, updated_at, resolved_at)
    VALUES (:ticket_id, :customer_id, :category, :subject, :description,
            :priority, :status, :channel, :created_at, :created_at, :resolved_at)
""")

_INSERT_RESPONSE = text("""
    INSERT INTO ticket_responses (ticket_id, response_text, response_type,
                                  confidence_score, tokens_used, response_time_ms)
    VALUES (:ticket_id, :response_text, 'ai', :confidence_score, :tokens_used, :response_time_ms)
""")

_INSERT_ESCALATION = text("""
    INSERT INTO escalations (ticket_id, escalation_reason)
    VALUES (:ticket_id, :escalation_reason)
""")

_INSERT_API_COST = text("""
    INSERT INTO api_costs (provider, model, input_tokens, output_tokens, cost_usd, ticket_id)
    VALUES (:provider, :model, :input_tokens, :output_tokens, :cost_usd, :ticket_id)
""")

_SELECT_TICKET = text("""
    SELECT t.ticket_id, t.customer_id, t.subject, t.description, t.priority,
           t.channel, t.category, t.status, t.created_at, t.resolved_at,
           r.response_text, r.confidence_score, e.escalation_reason
    FROM tickets t
    LEFT JOIN LATERAL (
        SELECT response_text, confidence_score
        FROM ticket_responses
        WHERE ticket_id = t.ticket_id
        ORDER BY created_at DESC, id DESC
        LIMIT 1
    ) r ON true
    LEFT JOIN LATERAL (
        SELECT escalation_reason
        FROM escalations
        WHERE ticket_id = t.ticket_id
        ORDER BY escalated_at DESC, id DESC
        LIMIT 1
    ) e ON true
    WHERE t.ticket_id = :ticket_id
""")


class PostgresTicketStore:
    """Ticket store backed by PostgreSQL through a SQLAlchemy connection pool"""

    backend = "postgresql"

    def __init__(self, engine: Engine):
        self.engine = engine

    # SQLAlchemy calls are blocking, so they run in a worker thread

    async def save(self, record: Dict[str, Any]) -> None:
        await asyncio.to_thread(self._save, record)

    async def get(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._get, ticket_id)

    async def health(self) -> str:
        return await asyncio.to_thread(self._health)

    def close(self) -> None:
        self.engine.dispose()

    def _save(self, record: Dict[str, Any]) -> None:
        llm_usage = record.get("llm")
        try:
            with self.engine.begin() as conn:
                conn.execute(_INSERT_TICKET, {
                    "ticket_id": record["ticket_id"],
                    "customer_id": record["customer_id"],
                    "category": record["category"],
                    "subject": record["subject"],
                    "description": record["description"],
                    "priority": record["priority"],
                    "status": record["status"],
                    "channel": record["channel"],
                    "created_at": record["created_at"],
                    "resolved_at": record["resolved_at"],
                })
                if record["response"]:
                    tokens_used = None
                    if llm_usage:
                        tokens_used = llm_usage["input_tokens"] + llm_usage["output_tokens"]
                    conn.execute(_INSERT_RESPONSE, {
                        "ticket_id": record["ticket_id"],
                        "response_text": record["response"],
                        "confidence_score": record["confidence"],
                        "tokens_used": tokens_used,
                        "response_time_ms": record["response_time_ms"],
                    })
                if record["escalated"]:
                    conn.execute(_INSERT_ESCALATION, {
                        "ticket_id": record["ticket_id"],
                        "escalation_reason": record["escalation_reason"],
                    })
                if llm_usage and settings.COST_TRACKING_ENABLED:
                    conn.execute(_INSERT_API_COST, {
                        "provider": llm_usage["provider"],
                        "model": llm_usage["model"],
                        "input_tokens": llm_usage["input_tokens"],
                        "output_tokens": llm_usage["output_tokens"],
                        "cost_usd": llm_usage["cost_usd"],
                        "ticket_id": record["ticket_id"],
                    })
        except SQLAlchemyError as exc:
            raise TicketStoreError(f"could not save ticket: {type(exc).__name__}") from exc

    def _get(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        try:
            with self.engine.connect() as conn:
                row = conn.execute(_SELECT_TICKET, {"ticket_id": ticket_id}).mappings().first()
        except SQLAlchemyError as exc:
            raise TicketStoreError(f"could not load ticket: {type(exc).__name__}") from exc

        if row is None:
            return None
        return {
            "ticket_id": row["ticket_id"],
            "customer_id": row["customer_id"],
            "subject": row["subject"],
            "description": row["description"],
            "priority": row["priority"],
            "channel": row["channel"],
            "category": row["category"],
            "status": row["status"],
            "confidence": row["confidence_score"],
            "response": row["response_text"],
            "escalated": row["escalation_reason"] is not None,
            "escalation_reason": row["escalation_reason"],
            "created_at": _isoformat(row["created_at"]),
            "resolved_at": _isoformat(row["resolved_at"]),
        }

    def _health(self) -> str:
        try:
            with self.engine.connect() as conn:
                tickets_table = conn.execute(text("SELECT to_regclass('public.tickets')")).scalar()
        except SQLAlchemyError:
            return UNAVAILABLE
        # The schema is created by scripts/init_db.py
        return HEALTHY if tickets_table is not None else SCHEMA_MISSING


# ============================================================================
# Factory
# ============================================================================

def create_ticket_store():
    """
    Build the ticket store for the current configuration.

    The PostgreSQL engine connects lazily and reconnects on its own, so a
    database that is down at startup does not prevent the service from starting.
    """
    if not settings.database_configured:
        logger.warning(
            "DATABASE_URL is not configured: tickets are kept in process memory "
            "and are lost on restart"
        )
        return InMemoryTicketStore()

    try:
        engine = create_engine(
            make_engine_url(settings.DATABASE_URL),
            pool_size=settings.DATABASE_POOL_SIZE,
            max_overflow=settings.DATABASE_MAX_OVERFLOW,
            pool_timeout=settings.DATABASE_POOL_TIMEOUT,
            pool_recycle=settings.DATABASE_POOL_RECYCLE,
            pool_pre_ping=True,
            connect_args={"connect_timeout": _CONNECT_TIMEOUT_SECONDS},
        )
    except Exception as exc:
        # An unparseable URL must not stop the service from starting
        logger.error(f"DATABASE_URL could not be used ({type(exc).__name__}): using in-memory store")
        return InMemoryTicketStore()

    return PostgresTicketStore(engine)

"""
Ticket storage.

The in-memory store and the failure handling are tested without a database.
The PostgreSQL round trip runs only when TEST_DATABASE_URL points at a
database whose schema was created with scripts/init_db.py, for example:

    TEST_DATABASE_URL=postgresql://ai_agent:local_dev_password@localhost:5432/ai_support_db pytest
"""

import asyncio
import os
import uuid
from datetime import datetime

import pytest
from sqlalchemy import create_engine, text

from src import database
from src.database import (
    HEALTHY,
    NOT_CONFIGURED,
    UNAVAILABLE,
    InMemoryTicketStore,
    PostgresTicketStore,
    TicketStoreError,
    create_ticket_store,
    make_engine_url,
)


def make_record(ticket_id: str, **overrides):
    record = {
        "ticket_id": ticket_id,
        "customer_id": "cust-1",
        "subject": "Cannot log in",
        "description": "The login page rejects my password.",
        "priority": "high",
        "channel": "api",
        "category": "technical_support",
        "status": "resolved",
        "confidence": 0.9,
        "response": "Please reset your password from the login page.",
        "auto_resolved": True,
        "escalated": False,
        "escalation_reason": None,
        "created_at": datetime(2025, 1, 1, 12, 0, 0),
        "resolved_at": datetime(2025, 1, 1, 12, 0, 2),
        "response_time_ms": 1800,
        "llm": {
            "provider": "anthropic",
            "model": "claude-sonnet-5-5",
            "input_tokens": 120,
            "output_tokens": 40,
            "cost_usd": 0.00064,
        },
    }
    record.update(overrides)
    return record


# ============================================================================
# In-memory store
# ============================================================================

def test_in_memory_store_round_trip():
    store = InMemoryTicketStore()

    asyncio.run(store.save(make_record("TKT-1")))
    ticket = asyncio.run(store.get("TKT-1"))

    assert ticket["ticket_id"] == "TKT-1"
    assert ticket["status"] == "resolved"
    assert ticket["created_at"] == "2025-01-01T12:00:00"
    assert ticket["resolved_at"] == "2025-01-01T12:00:02"
    # Token usage and cost are internal and not part of the ticket view
    assert "llm" not in ticket
    assert asyncio.run(store.get("TKT-missing")) is None
    assert asyncio.run(store.health()) == NOT_CONFIGURED


def test_in_memory_store_drops_oldest_ticket_when_full():
    store = InMemoryTicketStore(max_tickets=2)

    for ticket_id in ("TKT-1", "TKT-2", "TKT-3"):
        asyncio.run(store.save(make_record(ticket_id)))

    assert asyncio.run(store.get("TKT-1")) is None
    assert asyncio.run(store.get("TKT-2")) is not None
    assert asyncio.run(store.get("TKT-3")) is not None


# ============================================================================
# Store selection
# ============================================================================

def test_engine_url_uses_the_psycopg2_driver():
    url = make_engine_url("postgresql://user:secret@db-host:5432/ai_support_db")

    assert url.drivername == "postgresql+psycopg2"
    assert url.host == "db-host"
    assert url.database == "ai_support_db"


def test_explicit_driver_is_kept():
    assert make_engine_url("postgresql+psycopg2://u:p@h/db").drivername == "postgresql+psycopg2"


def test_store_is_in_memory_without_database_url(monkeypatch):
    monkeypatch.setattr(database.settings, "DATABASE_URL", None)

    assert isinstance(create_ticket_store(), InMemoryTicketStore)


def test_store_is_in_memory_for_placeholder_url(monkeypatch):
    monkeypatch.setattr(
        database.settings,
        "DATABASE_URL",
        "postgresql://ai_agent:CHANGE_ME@postgres-service:5432/ai_support_db",
    )

    assert isinstance(create_ticket_store(), InMemoryTicketStore)


def test_store_is_in_memory_for_unusable_url(monkeypatch):
    monkeypatch.setattr(database.settings, "DATABASE_URL", "not a database url")

    assert isinstance(create_ticket_store(), InMemoryTicketStore)


def test_store_is_postgres_when_configured(monkeypatch):
    # Creating the engine does not connect, so no database is needed here
    monkeypatch.setattr(
        database.settings, "DATABASE_URL", "postgresql://user:secret@127.0.0.1:5432/ai_support_db"
    )

    store = create_ticket_store()
    try:
        assert isinstance(store, PostgresTicketStore)
        assert store.backend == "postgresql"
        assert store.engine.pool.size() == database.settings.DATABASE_POOL_SIZE
    finally:
        store.close()


# ============================================================================
# PostgreSQL store: failure handling (SQLite stands in for a broken database)
# ============================================================================

def test_postgres_store_reports_failures_as_store_errors():
    # An empty SQLite database has none of the tables, so every statement fails
    # the way it does when the PostgreSQL database is unreachable or not set up.
    store = PostgresTicketStore(create_engine("sqlite://"))
    try:
        with pytest.raises(TicketStoreError):
            asyncio.run(store.save(make_record("TKT-1")))
        with pytest.raises(TicketStoreError):
            asyncio.run(store.get("TKT-1"))
        assert asyncio.run(store.health()) == UNAVAILABLE
    finally:
        store.close()


# ============================================================================
# PostgreSQL store: round trip against a real database (optional)
# ============================================================================

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


@pytest.fixture
def postgres_store():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    store = PostgresTicketStore(create_engine(make_engine_url(TEST_DATABASE_URL)))
    created = []
    yield store, created
    with store.engine.begin() as conn:
        for ticket_id in created:
            conn.execute(text("DELETE FROM api_costs WHERE ticket_id = :id"), {"id": ticket_id})
            conn.execute(text("DELETE FROM tickets WHERE ticket_id = :id"), {"id": ticket_id})
    store.close()


def test_postgres_store_round_trip(postgres_store):
    store, created = postgres_store
    ticket_id = f"TKT-TEST-{uuid.uuid4().hex[:12].upper()}"
    created.append(ticket_id)

    assert asyncio.run(store.health()) == HEALTHY
    asyncio.run(store.save(make_record(ticket_id)))
    ticket = asyncio.run(store.get(ticket_id))

    assert ticket["ticket_id"] == ticket_id
    assert ticket["category"] == "technical_support"
    assert ticket["status"] == "resolved"
    assert ticket["confidence"] == pytest.approx(0.9)
    assert ticket["response"] == "Please reset your password from the login page."
    assert ticket["escalated"] is False
    assert ticket["created_at"] == "2025-01-01T12:00:00"

    with store.engine.connect() as conn:
        cost = conn.execute(
            text("SELECT provider, input_tokens, output_tokens FROM api_costs WHERE ticket_id = :id"),
            {"id": ticket_id},
        ).one()
    assert tuple(cost) == ("anthropic", 120, 40)


def test_postgres_store_records_escalations(postgres_store):
    store, created = postgres_store
    ticket_id = f"TKT-TEST-{uuid.uuid4().hex[:12].upper()}"
    created.append(ticket_id)

    asyncio.run(store.save(make_record(
        ticket_id,
        status="open",
        confidence=None,
        response=None,
        auto_resolved=False,
        escalated=True,
        escalation_reason="llm_unavailable",
        resolved_at=None,
        llm=None,
    )))
    ticket = asyncio.run(store.get(ticket_id))

    assert ticket["status"] == "open"
    assert ticket["escalated"] is True
    assert ticket["escalation_reason"] == "llm_unavailable"
    assert ticket["response"] is None
    assert ticket["resolved_at"] is None
    assert asyncio.run(store.get("TKT-TEST-MISSING")) is None

"""Ticket request path with the LLM provider SDK calls mocked"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx2
import pytest
from prometheus_client import REGISTRY

from src.config import settings
from src.core import agent
from src.services import llm

TICKET = {
    "customer_id": "cust_12345",
    "subject": "Unable to access dashboard",
    "description": "Getting 403 error when trying to log in",
    "priority": "high",
    "channel": "email",
}


def llm_json(category="technical_support", confidence=0.92, response="Please clear your browser cache and sign in again."):
    return json.dumps({"category": category, "confidence": confidence, "response": response})


def anthropic_message(text, stop_reason="end_turn", input_tokens=120, output_tokens=80):
    """Shape of an Anthropic Messages API reply, including a leading thinking block"""
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
    )


def openai_completion(text, finish_reason="stop", prompt_tokens=100, completion_tokens=60):
    """Shape of an OpenAI Chat Completions reply"""
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
    )


@pytest.fixture
def anthropic_create(monkeypatch):
    """Configure a fake Anthropic key and replace the SDK client with a mock"""
    create = AsyncMock(return_value=anthropic_message(llm_json()))
    fake_client = SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setattr(llm, "_get_anthropic_client", lambda: fake_client)
    return create


@pytest.fixture
def openai_create(monkeypatch):
    """Configure a fake OpenAI key and replace the SDK client with a mock"""
    create = AsyncMock(return_value=openai_completion(llm_json()))
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setattr(llm, "_get_openai_client", lambda: fake_client)
    return create


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_confident_reply_resolves_ticket(client, anthropic_create):
    response = client.post("/api/v1/tickets", json=TICKET)

    assert response.status_code == 200
    body = response.json()
    assert body["ticket_id"].startswith("TKT-")
    assert body["status"] == "resolved"
    assert body["category"] == "technical_support"
    assert body["confidence"] == pytest.approx(0.92)
    assert body["auto_resolved"] is True
    assert body["escalated"] is False
    assert body["escalation_reason"] is None
    assert body["response"] == "Please clear your browser cache and sign in again."


def test_anthropic_request_uses_configured_model_and_structured_output(client, anthropic_create):
    client.post("/api/v1/tickets", json=TICKET)

    anthropic_create.assert_awaited_once()
    kwargs = anthropic_create.await_args.kwargs
    assert kwargs["model"] == settings.LLM_PRIMARY_MODEL
    assert kwargs["max_tokens"] == settings.LLM_MAX_TOKENS
    assert kwargs["system"] == agent.SYSTEM_PROMPT
    assert kwargs["output_config"]["format"] == {"type": "json_schema", "schema": agent.RESPONSE_SCHEMA}
    assert kwargs["output_config"]["effort"] == settings.LLM_EFFORT
    # The Anthropic Messages API rejects sampling parameters
    assert "temperature" not in kwargs
    prompt = kwargs["messages"][0]["content"]
    assert TICKET["subject"] in prompt
    assert TICKET["description"] in prompt


def test_created_ticket_can_be_retrieved(client, anthropic_create):
    created = client.post("/api/v1/tickets", json=TICKET).json()

    response = client.get(f"/api/v1/tickets/{created['ticket_id']}")

    assert response.status_code == 200
    body = response.json()
    assert body["ticket_id"] == created["ticket_id"]
    assert body["customer_id"] == TICKET["customer_id"]
    assert body["subject"] == TICKET["subject"]
    assert body["priority"] == "high"
    assert body["channel"] == "email"
    assert body["status"] == "resolved"
    assert body["category"] == "technical_support"
    assert body["response"] == created["response"]
    assert body["created_at"] is not None
    assert body["resolved_at"] is not None


def test_low_confidence_reply_is_escalated(client, anthropic_create):
    anthropic_create.return_value = anthropic_message(llm_json(category="billing_inquiry", confidence=0.4))

    body = client.post("/api/v1/tickets", json=TICKET).json()

    assert body["status"] == "open"
    assert body["category"] == "billing_inquiry"
    assert body["auto_resolved"] is False
    assert body["escalated"] is True
    assert body["escalation_reason"] == "low_confidence"
    # A low confidence draft is not sent to the customer
    assert body["response"] is None

    stored = client.get(f"/api/v1/tickets/{body['ticket_id']}").json()
    assert stored["status"] == "open"
    assert stored["escalated"] is True
    assert stored["resolved_at"] is None


def test_confidence_at_threshold_resolves(client, anthropic_create):
    anthropic_create.return_value = anthropic_message(llm_json(confidence=settings.AI_CONFIDENCE_THRESHOLD))

    assert client.post("/api/v1/tickets", json=TICKET).json()["auto_resolved"] is True


def test_ticket_is_escalated_when_no_llm_is_configured(client):
    body = client.post("/api/v1/tickets", json=TICKET).json()

    assert body["status"] == "open"
    assert body["escalated"] is True
    assert body["escalation_reason"] == "llm_unavailable"
    assert body["category"] == "general_inquiry"
    assert body["confidence"] is None


@pytest.mark.parametrize("text", [
    "I could not process this ticket.",
    '{"category": "technical_support", "confidence": "high", "response": "Hello"}',
    '{"category": "technical_support", "confidence": 0.9, "response": ""}',
    "[1, 2, 3]",
])
def test_unusable_llm_reply_is_escalated(client, anthropic_create, text):
    anthropic_create.return_value = anthropic_message(text)

    body = client.post("/api/v1/tickets", json=TICKET).json()

    assert body["escalated"] is True
    assert body["escalation_reason"] == "invalid_llm_response"


def test_json_wrapped_in_text_is_accepted(client, anthropic_create):
    anthropic_create.return_value = anthropic_message("```json\n" + llm_json() + "\n```")

    assert client.post("/api/v1/tickets", json=TICKET).json()["auto_resolved"] is True


def test_unknown_category_falls_back_to_general_inquiry(client, anthropic_create):
    anthropic_create.return_value = anthropic_message(llm_json(category="something_else"))

    assert client.post("/api/v1/tickets", json=TICKET).json()["category"] == "general_inquiry"


def test_fallback_provider_is_used_when_primary_fails(client, anthropic_create, openai_create):
    anthropic_create.side_effect = anthropic.APIConnectionError(
        request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    )
    errors_before = sample("ai_agent_llm_api_errors_total", provider="anthropic", error_type="APIConnectionError")

    body = client.post("/api/v1/tickets", json=TICKET).json()

    assert body["auto_resolved"] is True
    openai_create.assert_awaited_once()
    kwargs = openai_create.await_args.kwargs
    assert kwargs["model"] == settings.LLM_FALLBACK_MODEL
    assert kwargs["temperature"] == settings.LLM_TEMPERATURE
    assert kwargs["messages"][0] == {"role": "system", "content": agent.SYSTEM_PROMPT}
    errors_after = sample("ai_agent_llm_api_errors_total", provider="anthropic", error_type="APIConnectionError")
    assert errors_after == errors_before + 1


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
def test_refused_or_truncated_reply_is_escalated(client, anthropic_create, stop_reason):
    anthropic_create.return_value = anthropic_message(llm_json(), stop_reason=stop_reason)

    body = client.post("/api/v1/tickets", json=TICKET).json()

    assert body["escalated"] is True
    assert body["escalation_reason"] == "llm_unavailable"


def test_ticket_processing_updates_metrics(client, anthropic_create):
    model = settings.LLM_PRIMARY_MODEL
    processed = dict(category="technical_support", environment="test", channel="email")
    before = {
        "processed": sample("ai_agent_tickets_processed_total", **processed),
        "resolved": sample("ai_agent_tickets_resolved_auto_total", category="technical_support", confidence_tier="high"),
        "requests": sample("ai_agent_llm_api_requests_total", provider="anthropic", model=model, status="success"),
        "input": sample("ai_agent_llm_tokens_total", provider="anthropic", model=model, token_type="input"),
        "output": sample("ai_agent_llm_tokens_total", provider="anthropic", model=model, token_type="output"),
        "cost": sample("ai_agent_llm_api_cost_dollars_total", provider="anthropic", model=model),
        "duration": sample("ai_agent_response_duration_milliseconds_count"),
        "http": sample("ai_agent_http_requests_total", method="POST", endpoint="/api/v1/tickets", status="200"),
    }

    client.post("/api/v1/tickets", json=TICKET)

    assert sample("ai_agent_tickets_processed_total", **processed) == before["processed"] + 1
    assert sample(
        "ai_agent_tickets_resolved_auto_total", category="technical_support", confidence_tier="high"
    ) == before["resolved"] + 1
    assert sample(
        "ai_agent_llm_api_requests_total", provider="anthropic", model=model, status="success"
    ) == before["requests"] + 1
    assert sample(
        "ai_agent_llm_tokens_total", provider="anthropic", model=model, token_type="input"
    ) == before["input"] + 120
    assert sample(
        "ai_agent_llm_tokens_total", provider="anthropic", model=model, token_type="output"
    ) == before["output"] + 80
    assert sample("ai_agent_llm_api_cost_dollars_total", provider="anthropic", model=model) > before["cost"]
    assert sample("ai_agent_response_duration_milliseconds_count") == before["duration"] + 1
    assert sample(
        "ai_agent_http_requests_total", method="POST", endpoint="/api/v1/tickets", status="200"
    ) == before["http"] + 1


def test_escalation_is_counted(client):
    labels = dict(category="general_inquiry", escalation_reason="llm_unavailable")
    before = sample("ai_agent_tickets_escalated_total", **labels)

    client.post("/api/v1/tickets", json=TICKET)

    assert sample("ai_agent_tickets_escalated_total", **labels) == before + 1


def test_http_metrics_use_route_template(client):
    labels = dict(method="GET", endpoint="/api/v1/tickets/{ticket_id}", status="404")
    before = sample("ai_agent_http_requests_total", **labels)

    assert client.get("/api/v1/tickets/TKT-UNKNOWN").status_code == 404

    assert sample("ai_agent_http_requests_total", **labels) == before + 1


@pytest.mark.parametrize("payload", [
    {},
    {"subject": "Missing fields"},
    {**TICKET, "priority": "urgent"},
    {**TICKET, "subject": ""},
    {**TICKET, "channel": "x" * 21},
])
def test_invalid_ticket_payload_is_rejected(client, payload):
    assert client.post("/api/v1/tickets", json=payload).status_code == 422


def test_optional_fields_have_defaults(client):
    payload = {"customer_id": "cust_1", "subject": "Question", "description": "How do I export data?"}

    created = client.post("/api/v1/tickets", json=payload).json()
    stored = client.get(f"/api/v1/tickets/{created['ticket_id']}").json()

    assert stored["priority"] == "medium"
    assert stored["channel"] == "api"

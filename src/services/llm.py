"""
LLM Service
===========

Calls the configured LLM providers (Anthropic first, OpenAI as fallback by
default) and returns a JSON reply together with token usage.

A provider is only used when its API key is configured. When no provider is
configured, or every configured provider fails, LLMUnavailableError is raised
so that the caller can degrade gracefully (tickets are escalated to a human).
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

import anthropic
import openai

from monitoring.metrics_exporter import track_llm_call
from src.config import settings

logger = logging.getLogger(__name__)

# One retry per provider keeps the worst case latency of the request path
# bounded at roughly twice LLM_TIMEOUT_SECONDS per provider.
_MAX_RETRIES = 1

_anthropic_client: Optional[anthropic.AsyncAnthropic] = None
_openai_client: Optional[openai.AsyncOpenAI] = None


class LLMError(Exception):
    """Base class for LLM service errors"""


class LLMUnavailableError(LLMError):
    """No LLM provider is configured, or all configured providers failed"""


class LLMResponseError(LLMError):
    """A provider answered, but the answer cannot be used (refusal, truncation, empty)"""


# ============================================================================
# Clients
# ============================================================================

def _get_anthropic_client() -> anthropic.AsyncAnthropic:
    global _anthropic_client
    if _anthropic_client is None:
        _anthropic_client = anthropic.AsyncAnthropic(
            api_key=settings.ANTHROPIC_API_KEY,
            timeout=float(settings.LLM_TIMEOUT_SECONDS),
            max_retries=_MAX_RETRIES,
        )
    return _anthropic_client


def _get_openai_client() -> openai.AsyncOpenAI:
    global _openai_client
    if _openai_client is None:
        _openai_client = openai.AsyncOpenAI(
            api_key=settings.OPENAI_API_KEY,
            timeout=float(settings.LLM_TIMEOUT_SECONDS),
            max_retries=_MAX_RETRIES,
        )
    return _openai_client


async def close_clients() -> None:
    """Close provider HTTP clients. Called on application shutdown."""
    global _anthropic_client, _openai_client
    if _anthropic_client is not None:
        await _anthropic_client.close()
        _anthropic_client = None
    if _openai_client is not None:
        await _openai_client.close()
        _openai_client = None


# ============================================================================
# Provider Calls
# ============================================================================

async def _call_anthropic(model: str, system: str, prompt: str, schema: Dict[str, Any]) -> Dict[str, Any]:
    """Call the Anthropic Messages API and return the JSON text with usage"""
    output_config: Dict[str, Any] = {
        # Structured output: the reply is JSON that matches the schema
        "format": {"type": "json_schema", "schema": schema},
    }
    if settings.LLM_EFFORT:
        output_config["effort"] = settings.LLM_EFFORT

    response = await _get_anthropic_client().messages.create(
        model=model,
        max_tokens=settings.LLM_MAX_TOKENS,
        system=system,
        messages=[{"role": "user", "content": prompt}],
        output_config=output_config,
    )

    if response.stop_reason == "refusal":
        raise LLMResponseError("anthropic declined the request")
    if response.stop_reason == "max_tokens":
        raise LLMResponseError("anthropic reply was cut off at LLM_MAX_TOKENS")

    # A reply can start with thinking blocks, so select the text block by type
    text = next((block.text for block in response.content if block.type == "text"), None)
    if not text:
        raise LLMResponseError("anthropic reply contained no text")

    return {
        "text": text,
        "usage": {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
        },
    }


async def _call_openai(model: str, system: str, prompt: str, schema: Dict[str, Any]) -> Dict[str, Any]:
    """Call the OpenAI Chat Completions API and return the JSON text with usage"""
    # The JSON shape is requested in the system prompt; the schema argument is
    # not sent so that the call works with models without structured outputs.
    response = await _get_openai_client().chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        temperature=settings.LLM_TEMPERATURE,
        max_tokens=settings.LLM_MAX_TOKENS,
    )

    choice = response.choices[0]
    if choice.finish_reason == "length":
        raise LLMResponseError("openai reply was cut off at LLM_MAX_TOKENS")
    if choice.finish_reason == "content_filter":
        raise LLMResponseError("openai declined the request")
    text = choice.message.content
    if not text:
        raise LLMResponseError("openai reply contained no text")

    usage = response.usage
    return {
        "text": text,
        "usage": {
            "input_tokens": usage.prompt_tokens if usage else 0,
            "output_tokens": usage.completion_tokens if usage else 0,
        },
    }


_PROVIDER_CALLS = {
    "anthropic": _call_anthropic,
    "openai": _call_openai,
}


def _provider_configured(provider: str) -> bool:
    if provider == "anthropic":
        return settings.anthropic_configured
    if provider == "openai":
        return settings.openai_configured
    return False


def provider_chain() -> List[Tuple[str, str]]:
    """Return the configured (provider, model) pairs in the order they are tried"""
    candidates = [
        (settings.LLM_PRIMARY_PROVIDER, settings.LLM_PRIMARY_MODEL),
        (settings.LLM_FALLBACK_PROVIDER, settings.LLM_FALLBACK_MODEL),
    ]
    chain = []
    for provider, model in candidates:
        if provider not in _PROVIDER_CALLS:
            logger.warning(f"Unknown LLM provider '{provider}', skipping")
            continue
        if _provider_configured(provider) and (provider, model) not in chain:
            chain.append((provider, model))
    return chain


# ============================================================================
# Public API
# ============================================================================

async def complete_json(system: str, prompt: str, schema: Dict[str, Any]) -> Dict[str, Any]:
    """
    Ask the LLM for a JSON reply.

    Tries the primary provider, then the fallback provider. Returns a dict:
        {"text": str, "usage": {"input_tokens": int, "output_tokens": int},
         "provider": str, "model": str}

    Raises LLMUnavailableError when no provider is configured or all fail.
    """
    chain = provider_chain()
    if not chain:
        raise LLMUnavailableError("no LLM provider is configured")

    for provider, model in chain:
        # track_llm_call records latency, tokens, cost and errors per provider
        tracked_call = track_llm_call(provider=provider, model=model)(_PROVIDER_CALLS[provider])
        try:
            result = await tracked_call(model, system, prompt, schema)
        except LLMResponseError as exc:
            logger.warning(f"LLM reply from {provider}/{model} not usable: {exc}")
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError,
                openai.AuthenticationError, openai.PermissionDeniedError):
            logger.error(f"LLM provider {provider} rejected the API key")
        except (anthropic.NotFoundError, openai.NotFoundError):
            logger.error(f"LLM model {provider}/{model} not found; check the model ID")
        except (anthropic.RateLimitError, openai.RateLimitError):
            logger.warning(f"LLM provider {provider} is rate limiting requests")
        except (anthropic.APIStatusError, openai.APIStatusError) as exc:
            logger.error(f"LLM provider {provider} returned HTTP {exc.status_code}")
        except (anthropic.APIConnectionError, openai.APIConnectionError):
            logger.error(f"LLM provider {provider} could not be reached")
        else:
            result["provider"] = provider
            result["model"] = model
            return result

    raise LLMUnavailableError("all configured LLM providers failed")

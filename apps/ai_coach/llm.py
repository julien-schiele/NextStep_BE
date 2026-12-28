"""
The only module that talks to OpenAI (docs/v2-ai-coach-spec.md, section 4.4).

Views, services and tests never import `openai` for the call itself: tests mock
`get_client()`. Errors raised by the SDK (network, timeout, HTTP status, including
`insufficient_quota`) propagate unchanged; the caller classifies them
(`llm_errors.is_insufficient_quota`).

Why `responses.create` and not `responses.parse`: `parse()` validates the JSON inside
the SDK, so a truncated or malformed output raises before the caller can read
`usage`, and the tokens OpenAI billed would be lost. Here the request carries the
same strict JSON schema `parse()` would send, and parsing happens afterwards, so the
real token counts are always returned.
"""

from dataclasses import dataclass
from functools import lru_cache

from django.conf import settings
from openai import OpenAI
from openai.lib._parsing._responses import type_to_text_format_param
from pydantic import BaseModel, ValidationError

MAX_RETRIES = 1


@dataclass(frozen=True)
class LLMResult:
    """What the generator needs from one model call; never holds the raw output text."""

    parsed: BaseModel | None
    input_tokens: int
    output_tokens: int
    truncated: bool = False
    refused: bool = False
    parse_failed: bool = False


@lru_cache(maxsize=1)
def _client(api_key: str, timeout: float) -> OpenAI:
    return OpenAI(api_key=api_key, timeout=timeout, max_retries=MAX_RETRIES)


def get_client() -> OpenAI:
    return _client(settings.OPENAI_API_KEY, float(settings.AI_REQUEST_TIMEOUT_S))


def generate_structured(
    *, system_prompt: str, user_prompt: str, output_model: type[BaseModel]
) -> LLMResult:
    """One Responses API call constrained by `output_model` (strict Structured Outputs)."""
    request = {
        "model": settings.AI_MODEL_NAME,
        "instructions": system_prompt,
        "input": user_prompt,
        "text": {"format": type_to_text_format_param(output_model)},
        "max_output_tokens": settings.AI_MAX_OUTPUT_TOKENS,
        "store": False,
    }
    if settings.AI_REASONING_EFFORT:
        request["reasoning"] = {"effort": settings.AI_REASONING_EFFORT}

    response = get_client().responses.create(**request)

    usage = getattr(response, "usage", None)
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    tokens = {"input_tokens": input_tokens, "output_tokens": output_tokens}

    if getattr(response, "status", None) == "incomplete":
        details = getattr(response, "incomplete_details", None)
        if getattr(details, "reason", None) == "max_output_tokens":
            return LLMResult(parsed=None, truncated=True, **tokens)
        return LLMResult(parsed=None, parse_failed=True, **tokens)

    text, refused = _final_answer(response)
    if refused:
        return LLMResult(parsed=None, refused=True, **tokens)
    if text is None:
        return LLMResult(parsed=None, parse_failed=True, **tokens)
    try:
        parsed = output_model.model_validate_json(text)
    except ValidationError:
        return LLMResult(parsed=None, parse_failed=True, **tokens)
    return LLMResult(parsed=parsed, **tokens)


def _final_answer(response) -> tuple[str | None, bool]:
    """(output text of the final answer, whether the model refused)."""
    for output in getattr(response, "output", None) or []:
        if getattr(output, "type", None) != "message":
            continue
        # Same rule as the SDK's parse(): phases other than the final answer are not results.
        phase = getattr(output, "phase", None)
        if phase is not None and phase != "final_answer":
            continue
        for content in getattr(output, "content", None) or []:
            if content.type == "refusal":
                return None, True
            if content.type == "output_text":
                return content.text, False
    return None, False

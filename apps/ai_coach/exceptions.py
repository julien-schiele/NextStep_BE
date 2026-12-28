"""
AI Coach errors (docs/v2-ai-coach-spec.md, section 6).

`default_code` is the stable, language-independent `code` of the API error envelope;
`detail` is translated through the Accept-Language middleware and is what the web
frontend displays. `retry_after` (seconds) is also exposed as `wait`, which DRF's
exception handler turns into the Retry-After header.
"""

import math

from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import APIException, Throttled


class AIServiceError(APIException):
    def __init__(self, detail=None, code=None, *, retry_after: int | None = None):
        super().__init__(detail, code)
        self.retry_after = retry_after
        # DRF's exception handler sets Retry-After from `wait`.
        self.wait = retry_after


class PromptTooLarge(AIServiceError):
    """Layer 4: the prompt exceeds AI_MAX_PROMPT_TOKENS (no provider call)."""

    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "PROMPT_TOO_LARGE"
    default_detail = _("Your request is too long. Please shorten your notes.")

    def __init__(self, prompt_tokens: int, max_prompt_tokens: int):
        super().__init__()
        self.prompt_tokens = prompt_tokens
        self.max_prompt_tokens = max_prompt_tokens


class GlobalDailyCapReached(AIServiceError):
    """Layer 2: the app-wide 24h token budget is spent (circuit breaker)."""

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_code = "GLOBAL_DAILY_CAP_REACHED"
    default_detail = _("The AI coach has reached its daily limit. Please try again later.")


class UserQuotaExceeded(AIServiceError):
    """Layer 3: the user's 24h token or generation quota is spent."""

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_code = "USER_QUOTA_EXCEEDED"
    default_detail = _("You have reached your AI generation quota for the last 24 hours.")


class AIDisabled(AIServiceError):
    """AI Coach switched off: empty OPENAI_API_KEY or OpenAI credit exhausted (spec 4.4)."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "AI_DISABLED"
    default_detail = _("The AI coach is temporarily unavailable. Please try again later.")


class NotEnoughExercises(AIServiceError):
    """SQL grounding found fewer than AI_MIN_CATALOG_EXERCISES exercises (no provider call)."""

    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_code = "NOT_ENOUGH_EXERCISES"
    default_detail = _(
        "Not enough exercises match this goal and level to build a workout."
    )


class AIInvalidOutput(AIServiceError):
    """The model's output failed validation (unknown exercise, bounds, program rules)."""

    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_code = "AI_INVALID_OUTPUT"
    default_detail = _("The AI coach produced an invalid workout. Please try again.")


class AIOutputTruncated(AIServiceError):
    """The model stopped at AI_MAX_OUTPUT_TOKENS before finishing the workout."""

    status_code = status.HTTP_502_BAD_GATEWAY
    default_code = "AI_OUTPUT_TRUNCATED"
    default_detail = _(
        "The generated workout was too long and got cut off. Try fewer sessions or cycles."
    )


class AIProviderError(AIServiceError):
    """Network error, timeout, 5xx or rate limit on the OpenAI side."""

    status_code = status.HTTP_502_BAD_GATEWAY
    default_code = "AI_PROVIDER_ERROR"
    default_detail = _("The AI service did not answer. Please try again in a moment.")


class DraftAlreadySaved(AIServiceError):
    """save-program/ called again for a draft already saved; the body carries program_id."""

    status_code = status.HTTP_409_CONFLICT
    default_code = "DRAFT_ALREADY_SAVED"
    default_detail = _("This workout has already been saved.")

    def __init__(self, program_id):
        super().__init__()
        self.extra = {"program_id": str(program_id)}


class DraftExpired(AIServiceError):
    """save-program/ called after AI_DRAFT_TTL_HOURS."""

    status_code = status.HTTP_410_GONE
    default_code = "DRAFT_EXPIRED"
    default_detail = _("This generated workout has expired. Please generate a new one.")


class AIThrottled(Throttled):
    """
    Layer 1: DRF throttling (AIBurstThrottle / AISustainedThrottle).

    DRF's own Throttled formats its message before translating it, so the
    "Expected available in N seconds" part stays in English; this message is
    fully translated through this app's catalog.
    """

    default_code = "THROTTLED"

    def __init__(self, wait=None):
        if wait is None:
            detail = gettext("Too many AI requests. Please try again later.")
        else:
            wait = math.ceil(wait)
            detail = ngettext(
                "Too many AI requests. Please try again in %(wait)d second.",
                "Too many AI requests. Please try again in %(wait)d seconds.",
                wait,
            ) % {"wait": wait}
        APIException.__init__(self, detail, self.default_code)
        self.wait = wait

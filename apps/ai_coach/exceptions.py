"""
AI Coach errors (docs/v2-ai-coach-spec.md, section 6).

`default_code` is the stable, language-independent `code` of the API error envelope;
`detail` is translated through the Accept-Language middleware and is what the web
frontend displays. `retry_after` (seconds) feeds the Retry-After header on 429s.
"""

from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import APIException


class AIServiceError(APIException):
    def __init__(self, detail=None, code=None, *, retry_after: int | None = None):
        super().__init__(detail, code)
        self.retry_after = retry_after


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

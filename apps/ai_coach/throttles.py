"""
Layer 1 of the AI Coach guardrails (docs/v2-ai-coach-spec.md, section 5):
per authenticated user, 5 requests/min (burst) and 10 requests/hour (sustained).

Rates live in REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]. History is kept in the
default cache, a DatabaseCache shared by every gunicorn worker (spec P5): with a
per-process cache each worker would count on its own and the real limit would
be multiplied by the number of workers.

Only generate-program uses these (through AIGenerationThrottleMixin); quota/ and
save-program/ call no model and are not throttled.
"""

from rest_framework.throttling import UserRateThrottle

from apps.ai_coach.exceptions import AIThrottled


class _ExcludeOptionsMixin:
    """CORS preflights are not generation attempts (same idea as IsAuthenticatedExcludeOptions)."""

    def allow_request(self, request, view):
        if request.method == "OPTIONS":
            return True
        return super().allow_request(request, view)


class AIBurstThrottle(_ExcludeOptionsMixin, UserRateThrottle):
    scope = "ai_burst"


class AISustainedThrottle(_ExcludeOptionsMixin, UserRateThrottle):
    scope = "ai_sustained"


class AIGenerationThrottleMixin:
    """
    For the generate-program view. DRF runs throttles after authentication and
    permissions, so an anonymous request gets 401 and consumes nothing.
    """

    throttle_classes = [AIBurstThrottle, AISustainedThrottle]

    def throttled(self, request, wait):
        # 429 with code THROTTLED, a translated detail and Retry-After.
        raise AIThrottled(wait=wait)

from django.db import models
from django.utils.translation import gettext_lazy as _


class AIUsageStatus(models.TextChoices):
    # Reserved before the provider call; updated with real usage afterwards.
    PENDING = "pending", _("Pending")
    SUCCESS = "success", _("Success")
    # Parsed but failed server-side validation (unknown exercise, bounds, ProgramDataValidator).
    INVALID_OUTPUT = "invalid_output", _("Invalid output")
    # Provider stopped at max_output_tokens.
    TRUNCATED = "truncated", _("Truncated")
    # Network / timeout / 5xx: nothing billed, not counted as a generation.
    PROVIDER_ERROR = "provider_error", _("Provider error")
    # Refused before any provider call (quota, prompt too large, ...): 0 tokens.
    REJECTED = "rejected", _("Rejected")


class AIBlockingReason(models.TextChoices):
    """Why GET /api/ai/quota/ reports can_generate=false (precedence: first one wins)."""

    AI_DISABLED = "AI_DISABLED", _("AI coach disabled")
    GLOBAL_DAILY_CAP_REACHED = "GLOBAL_DAILY_CAP_REACHED", _("Daily limit of the AI coach reached")
    USER_QUOTA_EXCEEDED = "USER_QUOTA_EXCEEDED", _("Your daily quota is used up")

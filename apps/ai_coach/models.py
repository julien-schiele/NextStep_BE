from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.ai_coach.choices import AIUsageStatus
from apps.utils.models import AbstractBaseUUID, AbstractTimeStamped


class AIUsageLog(AbstractBaseUUID, AbstractTimeStamped, models.Model):
    """
    One row per AI generation attempt. Source of truth for the rolling-24h
    token/generation quotas (see docs/v2-ai-coach-spec.md, sections 3 and 5).
    """

    # SET_NULL: tokens of a deleted account must keep counting toward the global cap.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_usage_logs",
    )
    model_name = models.CharField(max_length=64)
    # While status is "pending", these hold the reservation (prompt estimate + max output).
    prompt_tokens = models.PositiveIntegerField(default=0)
    completion_tokens = models.PositiveIntegerField(default=0)
    total_tokens = models.PositiveIntegerField(default=0)
    estimated_cost_usd = models.DecimalField(
        max_digits=10, decimal_places=6, default=Decimal("0")
    )
    status = models.CharField(
        max_length=32,
        choices=AIUsageStatus.choices,
        default=AIUsageStatus.PENDING,
        db_index=True,
    )
    # Debugging only (e.g. PROMPT_TOO_LARGE); never prompt or completion text.
    error_code = models.CharField(max_length=64, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "created_at"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return f"AIUsageLog {self.id} ({self.status}, {self.total_tokens} tokens)"


class AIProgramDraft(AbstractBaseUUID, AbstractTimeStamped, models.Model):
    """
    A generated workout kept server-side until the user saves it (spec section 3).

    save-program/ only takes the draft id, so the client can never inject workout
    content, and saving is idempotent (saved_program is set once).
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="ai_program_drafts",
    )
    usage_log = models.OneToOneField(
        AIUsageLog,
        on_delete=models.PROTECT,
        related_name="draft",
    )
    # Language the texts were generated in (Accept-Language of generate-program/).
    language = models.CharField(max_length=8)
    # goal, level, sessions_per_cycle, cycles, notes
    request_params = models.JSONField()
    # name, description, focus, level, focus_axes, realistic_if, not_realistic_if,
    # content (validated Program.content blueprint)
    payload = models.JSONField()
    expires_at = models.DateTimeField(db_index=True)
    saved_program = models.ForeignKey(
        "programs.Program",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_drafts",
    )

    class Meta:
        indexes = [models.Index(fields=["user", "created_at"])]

    def __str__(self):
        return f"AIProgramDraft {self.id} ({self.user_id})"

"""
TokenBudgetGuard: token and cost guardrails of the AI Coach
(docs/v2-ai-coach-spec.md, section 5).

- Layer 4: prompt counted locally with tiktoken, rejected above AI_MAX_PROMPT_TOKENS.
- Layer 2: app-wide rolling-24h token budget (circuit breaker).
- Layer 3: per-user rolling-24h token and generation quota.
- AIUsageLog persistence: a `pending` row reserves the worst case (prompt + max output)
  before the provider call; `settle()` replaces it with the real usage and cost.
- Credit exhausted (spec 4.4): after OpenAI reports `insufficient_quota`, the AI Coach is
  off for everyone for AI_CREDIT_EXHAUSTED_COOLDOWN_MINUTES, and ADMIN_EMAIL is notified once.

Layer 1 (DRF throttling) lives on the view; the max_output_tokens cap of Layer 4 is
passed to the provider call using `max_output_tokens` from this guard.

Usage (view, later):
    guard = TokenBudgetGuard(request.user)
    log = guard.reserve(system_prompt, user_prompt)       # raises PromptTooLarge / GlobalDailyCapReached / UserQuotaExceeded
    ... call the provider with max_output_tokens=guard.max_output_tokens ...
    guard.settle(log, status=..., prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens)
    # or, when llm_errors.is_insufficient_quota(exc):
    guard.record_credit_exhausted(log)
    guard.ensure_enabled()                                # raises AIDisabled (503) with retry_after
"""

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache

import tiktoken
from django.conf import settings
from django.core.mail import send_mail
from django.db import connection, transaction
from django.db.models import Count, Min, Q, Sum
from django.utils import timezone

from apps.ai_coach.choices import AIBlockingReason, AIUsageStatus
from apps.ai_coach.exceptions import (
    AIDisabled,
    AIServiceError,
    GlobalDailyCapReached,
    PromptTooLarge,
    UserQuotaExceeded,
)
from apps.ai_coach.models import AIUsageLog
from apps.users.permissions import DEMO_EMAILS, is_demo_user

logger = logging.getLogger(__name__)

WINDOW = timedelta(hours=24)
# A pending row this old belongs to a crashed request: it is settled as provider_error
# (reserved tokens kept, no longer counted as a generation).
STALE_PENDING_AFTER = timedelta(minutes=10)
STALE_PENDING_ERROR_CODE = "STALE_PENDING"
# error_code of a call refused by OpenAI because the prepaid credit is spent.
INSUFFICIENT_QUOTA_ERROR_CODE = "INSUFFICIENT_QUOTA"

FALLBACK_ENCODING = "o200k_base"
# Chat-format overhead (role/separators) per message, and for priming the reply.
TOKENS_PER_MESSAGE = 3
TOKENS_REPLY_PRIMING = 3

# Serializes every quota check + reservation across workers (pg_advisory_xact_lock).
ADVISORY_LOCK_KEY = 0x41495F51554F5441  # "AI_QUOTA"

# Calls that reached (or may reach) the provider; provider_error and rejected are not counted.
COUNTED_GENERATION_STATUSES = (
    AIUsageStatus.PENDING,
    AIUsageStatus.SUCCESS,
    AIUsageStatus.INVALID_OUTPUT,
    AIUsageStatus.TRUNCATED,
)
SETTLE_STATUSES = (
    AIUsageStatus.SUCCESS,
    AIUsageStatus.INVALID_OUTPUT,
    AIUsageStatus.TRUNCATED,
    AIUsageStatus.PROVIDER_ERROR,
)

ONE_MILLION = Decimal(1_000_000)
COST_QUANTUM = Decimal("0.000001")  # AIUsageLog.estimated_cost_usd has 6 decimal places


@lru_cache(maxsize=8)
def get_encoding(model_name: str) -> tiktoken.Encoding:
    """Encoding of the model, or o200k_base (GPT-4o / GPT-5 family) when tiktoken doesn't know it."""
    try:
        return tiktoken.encoding_for_model(model_name)
    except KeyError:
        return tiktoken.get_encoding(FALLBACK_ENCODING)


@dataclass(frozen=True)
class UsageSnapshot:
    tokens_used: int
    generations_used: int
    # Oldest row of the window that counts (tokens > 0 or counted generation).
    oldest_counted_at: datetime | None

    @property
    def resets_at(self) -> datetime | None:
        return self.oldest_counted_at + WINDOW if self.oldest_counted_at else None


@dataclass(frozen=True)
class QuotaStatus:
    """What GET /api/ai/quota/ returns (global figures are never exposed)."""

    usage: UsageSnapshot
    tokens_limit: int
    generations_limit: int
    blocking_reason: str | None

    @property
    def can_generate(self) -> bool:
        return self.blocking_reason is None


class TokenBudgetGuard:
    def __init__(self, user):
        # Prices only feed AIUsageLog.estimated_cost_usd (spend tracking); no limit uses them.
        # Unset → cost recorded as 0; token counts stay exact, so cost can be recomputed later.
        self.input_price = settings.AI_PRICE_INPUT_PER_1M_USD or Decimal("0")
        self.output_price = settings.AI_PRICE_OUTPUT_PER_1M_USD or Decimal("0")

        self.user = user
        self.model_name = settings.AI_MODEL_NAME
        self.max_prompt_tokens = settings.AI_MAX_PROMPT_TOKENS
        self.max_output_tokens = settings.AI_MAX_OUTPUT_TOKENS
        # Two separate global pools (decision D1): demo accounts, shared by every visitor,
        # have their own per-account limits and their own global budget, and their usage
        # never counts against the real users' pool.
        self.is_demo = is_demo_user(user)
        if self.is_demo:
            self.global_token_limit = settings.AI_DEMO_GLOBAL_DAILY_TOKEN_LIMIT
            self.user_token_limit = settings.AI_DEMO_USER_DAILY_TOKEN_LIMIT
            self.user_max_generations = settings.AI_DEMO_USER_DAILY_MAX_GENERATIONS
        else:
            self.global_token_limit = settings.AI_GLOBAL_DAILY_TOKEN_LIMIT
            self.user_token_limit = settings.AI_USER_DAILY_TOKEN_LIMIT
            self.user_max_generations = settings.AI_USER_DAILY_MAX_GENERATIONS
        self.credit_cooldown = timedelta(minutes=settings.AI_CREDIT_EXHAUSTED_COOLDOWN_MINUTES)

    # ----------------- LAYER 4: PROMPT SIZE -----------------

    def count_prompt_tokens(self, system_prompt: str, user_prompt: str) -> int:
        """
        Local estimate of the prompt's input tokens. The JSON schema OpenAI adds for
        Structured Outputs is not included; quotas use the real usage after the call.
        """
        encoding = get_encoding(self.model_name)
        tokens = TOKENS_REPLY_PRIMING
        for text in (system_prompt, user_prompt):
            tokens += TOKENS_PER_MESSAGE + len(encoding.encode(text))
        return tokens

    # ----------------- RESERVATION (L4 → L2 → L3) -----------------

    def reserve(self, system_prompt: str, user_prompt: str) -> AIUsageLog:
        """
        Run Layers 4, 2 and 3, then create a `pending` AIUsageLog reserving
        prompt tokens + max output tokens. On refusal, log a `rejected` row
        (0 tokens) and raise the matching AIServiceError.

        While the OpenAI credit is known to be exhausted, raise AIDisabled first,
        without any row (nothing was attempted).
        """
        self.ensure_enabled()

        prompt_tokens = self.count_prompt_tokens(system_prompt, user_prompt)
        if prompt_tokens > self.max_prompt_tokens:
            error = PromptTooLarge(prompt_tokens, self.max_prompt_tokens)
            self.log_rejection(error.default_code)
            raise error

        reservation = prompt_tokens + self.max_output_tokens
        error: AIServiceError | None = None

        with transaction.atomic():
            self._acquire_quota_lock()
            now = timezone.now()
            self._expire_stale_pending(now)

            global_usage = self._pool_usage(now)
            if global_usage.tokens_used + reservation > self.global_token_limit:
                error = GlobalDailyCapReached(
                    retry_after=self._retry_after(global_usage, now)
                )
            else:
                user_usage = self._usage(now, user=self.user)
                if (
                    user_usage.tokens_used >= self.user_token_limit
                    or user_usage.generations_used >= self.user_max_generations
                ):
                    error = UserQuotaExceeded(
                        retry_after=self._retry_after(user_usage, now)
                    )
                else:
                    return AIUsageLog.objects.create(
                        user=self.user,
                        model_name=self.model_name,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=self.max_output_tokens,
                        total_tokens=reservation,
                        status=AIUsageStatus.PENDING,
                    )

        # Outside the transaction, so the rejected row is committed.
        self.log_rejection(error.default_code)
        raise error

    def log_rejection(self, error_code: str) -> AIUsageLog:
        """Record a refusal before any provider call (also used for NOT_ENOUGH_EXERCISES)."""
        return AIUsageLog.objects.create(
            user=self.user,
            model_name=self.model_name,
            status=AIUsageStatus.REJECTED,
            error_code=error_code,
        )

    # ----------------- CREDIT EXHAUSTED (spec 4.4) -----------------

    def credit_exhausted_until(self) -> datetime | None:
        """End of the current switch-off, or None when the AI Coach is available."""
        latest = (
            AIUsageLog.objects.filter(
                error_code=INSUFFICIENT_QUOTA_ERROR_CODE,
                created_at__gte=timezone.now() - self.credit_cooldown,
            )
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        return latest + self.credit_cooldown if latest else None

    def ensure_enabled(self) -> None:
        """Raise AIDisabled (503) while the OpenAI credit is known to be exhausted."""
        until = self.credit_exhausted_until()
        if until is not None:
            seconds = math.ceil((until - timezone.now()).total_seconds())
            raise AIDisabled(retry_after=max(1, seconds))

    def record_credit_exhausted(self, log: AIUsageLog) -> AIUsageLog:
        """
        Settle a pending call that OpenAI refused with `insufficient_quota`: provider_error,
        0 tokens, not a generation. Notify ADMIN_EMAIL once per cooldown window.
        """
        with transaction.atomic():
            # Same lock as reserve(): two simultaneous refusals send a single email.
            self._acquire_quota_lock()
            already_known = (
                AIUsageLog.objects.filter(
                    error_code=INSUFFICIENT_QUOTA_ERROR_CODE,
                    created_at__gte=timezone.now() - self.credit_cooldown,
                )
                .exclude(pk=log.pk)
                .exists()
            )
            settled = self.settle(
                log,
                status=AIUsageStatus.PROVIDER_ERROR,
                error_code=INSUFFICIENT_QUOTA_ERROR_CODE,
            )
            if not already_known:
                transaction.on_commit(self._notify_admin_credit_exhausted)
        return settled

    def _notify_admin_credit_exhausted(self) -> None:
        if not settings.ADMIN_EMAIL:
            logger.warning("OpenAI credit exhausted; ADMIN_EMAIL is not set, no alert sent.")
            return
        minutes = int(self.credit_cooldown.total_seconds() // 60)
        try:
            send_mail(
                subject="⚠️ AI Coach disabled: OpenAI credit exhausted",
                message=(
                    "OpenAI refused a generation with `insufficient_quota`: the prepaid API credit is spent.\n\n"
                    f"The AI Coach is disabled for every user for {minutes} minutes, then the next request "
                    "tries OpenAI again. Top up the credit on the OpenAI platform and it resumes by itself.\n\n"
                    f"Model: {self.model_name}"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[settings.ADMIN_EMAIL],
            )
        except Exception:
            # The alert must never break the user's request.
            logger.exception("Could not send the OpenAI credit-exhausted alert.")

    # ----------------- SETTLEMENT -----------------

    def settle(
        self,
        log: AIUsageLog,
        *,
        status: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        error_code: str = "",
    ) -> AIUsageLog:
        """Replace a pending reservation with the real usage and its estimated cost."""
        if status not in SETTLE_STATUSES:
            raise ValueError(f"Cannot settle an AI usage log with status '{status}'.")
        for name, value in (("prompt_tokens", prompt_tokens), ("completion_tokens", completion_tokens)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer, got {value!r}.")

        with transaction.atomic():
            locked = AIUsageLog.objects.select_for_update().get(pk=log.pk)
            if locked.user_id != self.user.pk:
                raise ValueError("This AI usage log belongs to another user.")
            if locked.status != AIUsageStatus.PENDING:
                raise ValueError(f"AI usage log {locked.pk} is already settled ({locked.status}).")

            locked.status = status
            locked.prompt_tokens = prompt_tokens
            locked.completion_tokens = completion_tokens
            locked.total_tokens = prompt_tokens + completion_tokens
            locked.estimated_cost_usd = self.estimate_cost(prompt_tokens, completion_tokens)
            locked.error_code = error_code
            locked.save(
                update_fields=[
                    "status",
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "estimated_cost_usd",
                    "error_code",
                    "updated_at",
                ]
            )
        return locked

    def estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> Decimal:
        cost = (
            Decimal(prompt_tokens) * self.input_price
            + Decimal(completion_tokens) * self.output_price
        ) / ONE_MILLION
        return cost.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)

    # ----------------- USAGE -----------------

    def quota_status(self) -> QuotaStatus:
        """
        Read-only view of the same checks reserve() runs, without writing anything.

        Precedence: AI_DISABLED (empty key or credit exhausted) > GLOBAL_DAILY_CAP_REACHED
        > USER_QUOTA_EXCEEDED. The global check uses the smallest possible reservation
        (max output tokens), so the button is only disabled when no call could pass.
        """
        now = timezone.now()
        usage = self._usage(now, user=self.user)
        if not settings.OPENAI_API_KEY or self.credit_exhausted_until():
            reason = AIBlockingReason.AI_DISABLED
        elif self._pool_usage(now).tokens_used + self.max_output_tokens > self.global_token_limit:
            reason = AIBlockingReason.GLOBAL_DAILY_CAP_REACHED
        elif (
            usage.tokens_used >= self.user_token_limit
            or usage.generations_used >= self.user_max_generations
        ):
            reason = AIBlockingReason.USER_QUOTA_EXCEEDED
        else:
            reason = None
        return QuotaStatus(
            usage=usage,
            tokens_limit=self.user_token_limit,
            generations_limit=self.user_max_generations,
            blocking_reason=reason.value if reason else None,
        )

    def get_user_usage(self) -> UsageSnapshot:
        """Current user's rolling-24h usage (for GET /api/ai/quota/)."""
        return self._usage(timezone.now(), user=self.user)

    def _pool_usage(self, now: datetime) -> UsageSnapshot:
        """Layer 2 usage of the pool this user belongs to (demo or real users)."""
        demo = Q(user__email__in=DEMO_EMAILS)
        # Rows of deleted accounts (user=NULL) stay in the real users' pool.
        return self._usage(now, pool=demo if self.is_demo else ~demo)

    def _usage(self, now: datetime, user=None, pool: Q | None = None) -> UsageSnapshot:
        qs = AIUsageLog.objects.filter(created_at__gte=now - WINDOW)
        if user is not None:
            qs = qs.filter(user=user)
        if pool is not None:
            qs = qs.filter(pool)
        counted = Q(status__in=COUNTED_GENERATION_STATUSES)
        agg = qs.aggregate(
            tokens=Sum("total_tokens"),
            generations=Count("id", filter=counted),
            oldest=Min("created_at", filter=counted | Q(total_tokens__gt=0)),
        )
        return UsageSnapshot(
            tokens_used=agg["tokens"] or 0,
            generations_used=agg["generations"],
            oldest_counted_at=agg["oldest"],
        )

    @staticmethod
    def _retry_after(usage: UsageSnapshot, now: datetime) -> int | None:
        if usage.resets_at is None:
            return None
        return max(1, math.ceil((usage.resets_at - now).total_seconds()))

    @staticmethod
    def _acquire_quota_lock() -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ADVISORY_LOCK_KEY])

    @staticmethod
    def _expire_stale_pending(now: datetime) -> None:
        AIUsageLog.objects.filter(
            status=AIUsageStatus.PENDING,
            created_at__lt=now - STALE_PENDING_AFTER,
        ).update(
            status=AIUsageStatus.PROVIDER_ERROR,
            error_code=STALE_PENDING_ERROR_CODE,
            updated_at=now,
        )

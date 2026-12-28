import threading
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.ai_coach.choices import AIUsageStatus
from apps.ai_coach.exceptions import (
    GlobalDailyCapReached,
    PromptTooLarge,
    UserQuotaExceeded,
)
from apps.ai_coach.models import AIUsageLog
from apps.ai_coach.token_budget import (
    STALE_PENDING_ERROR_CODE,
    TokenBudgetGuard,
    get_encoding,
)
from apps.users.factories import UserFactory

# Spec defaults (docs/v2-ai-coach-spec.md, section 8) + test prices.
AI_SETTINGS = dict(
    AI_MODEL_NAME="gpt-5.4-mini",
    AI_GLOBAL_DAILY_TOKEN_LIMIT=50000,
    AI_USER_DAILY_TOKEN_LIMIT=5000,
    AI_USER_DAILY_MAX_GENERATIONS=3,
    AI_MAX_PROMPT_TOKENS=1500,
    AI_MAX_OUTPUT_TOKENS=1200,
    AI_PRICE_INPUT_PER_1M_USD=Decimal("0.25"),
    AI_PRICE_OUTPUT_PER_1M_USD=Decimal("2.00"),
)

SYSTEM_PROMPT = "You are a strength coach. Answer with the requested JSON only."
USER_PROMPT = "Goal: general_fitness. Level: beginner. Sessions per cycle: 3. Cycles: 2."


def make_log(user, *, total=0, status=AIUsageStatus.SUCCESS, age=None):
    log = AIUsageLog.objects.create(
        user=user,
        model_name="gpt-5.4-mini",
        prompt_tokens=total,
        total_tokens=total,
        status=status,
    )
    if age is not None:
        # created_at is auto_now_add: move it with a queryset update.
        AIUsageLog.objects.filter(pk=log.pk).update(created_at=timezone.now() - age)
    return log


@override_settings(**AI_SETTINGS)
class GuardTestCase(TestCase):
    def setUp(self):
        self.user = UserFactory()
        self.other_user = UserFactory()
        self.guard = TokenBudgetGuard(self.user)
        self.prompt_tokens = self.guard.count_prompt_tokens(SYSTEM_PROMPT, USER_PROMPT)
        self.reservation = self.prompt_tokens + AI_SETTINGS["AI_MAX_OUTPUT_TOKENS"]

    def reserve(self, guard=None):
        return (guard or self.guard).reserve(SYSTEM_PROMPT, USER_PROMPT)

    def assert_rejected_log(self, error_code, user=None):
        log = AIUsageLog.objects.filter(status=AIUsageStatus.REJECTED).latest("created_at")
        self.assertEqual(log.error_code, error_code)
        self.assertEqual(log.user, user or self.user)
        self.assertEqual(log.total_tokens, 0)
        self.assertEqual(log.estimated_cost_usd, Decimal("0"))

    def assert_no_pending(self):
        self.assertFalse(AIUsageLog.objects.filter(status=AIUsageStatus.PENDING).exists())


# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────
class ConfigurationTests(GuardTestCase):
    def test_missing_prices_record_zero_cost_but_exact_tokens(self):
        with override_settings(AI_PRICE_INPUT_PER_1M_USD=None, AI_PRICE_OUTPUT_PER_1M_USD=None):
            guard = TokenBudgetGuard(self.user)
            log = guard.settle(
                self.reserve(guard), status=AIUsageStatus.SUCCESS, prompt_tokens=900, completion_tokens=600
            )
        self.assertEqual(log.estimated_cost_usd, Decimal("0"))
        self.assertEqual((log.prompt_tokens, log.completion_tokens, log.total_tokens), (900, 600, 1500))

    def test_one_missing_price_only_zeroes_that_side(self):
        with override_settings(AI_PRICE_OUTPUT_PER_1M_USD=None):
            guard = TokenBudgetGuard(self.user)
        self.assertEqual(guard.estimate_cost(900, 600), Decimal("0.000225"))  # input side only

    def test_prices_do_not_affect_limits(self):
        make_log(self.user, total=5000)
        with override_settings(AI_PRICE_INPUT_PER_1M_USD=None, AI_PRICE_OUTPUT_PER_1M_USD=None):
            with self.assertRaises(UserQuotaExceeded):
                self.reserve(TokenBudgetGuard(self.user))

    def test_exposes_max_output_tokens_for_the_provider_call(self):
        self.assertEqual(self.guard.max_output_tokens, 1200)


# ─────────────────────────────────────────────────────────────────────────────
# Layer 4: tiktoken prompt counting
# ─────────────────────────────────────────────────────────────────────────────
class PromptTokenCountingTests(GuardTestCase):
    def test_count_is_tiktoken_tokens_plus_chat_overhead(self):
        encoding = get_encoding("gpt-5.4-mini")
        expected = (
            3  # reply priming
            + 3 + len(encoding.encode(SYSTEM_PROMPT))
            + 3 + len(encoding.encode(USER_PROMPT))
        )
        self.assertEqual(self.prompt_tokens, expected)

    def test_empty_prompts_count_only_the_overhead(self):
        self.assertEqual(self.guard.count_prompt_tokens("", ""), 9)

    def test_non_ascii_text_is_counted(self):
        self.assertGreater(
            self.guard.count_prompt_tokens("", "Séance d'échauffement, élan, 30 s"), 9
        )

    def test_unknown_model_falls_back_to_o200k_base(self):
        self.assertEqual(get_encoding("not-a-real-model-xyz").name, "o200k_base")

    def test_prompt_exactly_at_limit_is_accepted(self):
        with override_settings(AI_MAX_PROMPT_TOKENS=self.prompt_tokens):
            log = self.reserve(TokenBudgetGuard(self.user))
        self.assertEqual(log.status, AIUsageStatus.PENDING)

    def test_prompt_one_token_over_limit_is_rejected(self):
        with override_settings(AI_MAX_PROMPT_TOKENS=self.prompt_tokens - 1):
            with self.assertRaises(PromptTooLarge) as ctx:
                self.reserve(TokenBudgetGuard(self.user))
        self.assertEqual(ctx.exception.prompt_tokens, self.prompt_tokens)
        self.assertEqual(ctx.exception.max_prompt_tokens, self.prompt_tokens - 1)
        self.assert_rejected_log("PROMPT_TOO_LARGE")
        self.assert_no_pending()

    def test_default_limit_of_1500_rejects_a_long_prompt(self):
        long_prompt = "squat " * 1600
        self.assertGreater(self.guard.count_prompt_tokens(SYSTEM_PROMPT, long_prompt), 1500)
        with self.assertRaises(PromptTooLarge) as ctx:
            self.guard.reserve(SYSTEM_PROMPT, long_prompt)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.get_codes(), "PROMPT_TOO_LARGE")

    def test_prompt_size_is_checked_before_quotas(self):
        for _ in range(3):
            make_log(self.user, total=100)
        with self.assertRaises(PromptTooLarge):
            self.guard.reserve(SYSTEM_PROMPT, "squat " * 1600)


# ─────────────────────────────────────────────────────────────────────────────
# Reservation (pending AIUsageLog)
# ─────────────────────────────────────────────────────────────────────────────
class ReservationTests(GuardTestCase):
    def test_reserve_creates_pending_log_with_worst_case_reservation(self):
        log = self.reserve()
        log.refresh_from_db()
        self.assertEqual(log.user, self.user)
        self.assertEqual(log.model_name, "gpt-5.4-mini")
        self.assertEqual(log.status, AIUsageStatus.PENDING)
        self.assertEqual(log.prompt_tokens, self.prompt_tokens)
        self.assertEqual(log.completion_tokens, 1200)
        self.assertEqual(log.total_tokens, self.reservation)
        self.assertEqual(log.estimated_cost_usd, Decimal("0"))
        self.assertIsNotNone(log.created_at)

    def test_pending_reservation_counts_immediately(self):
        self.reserve()
        usage = self.guard.get_user_usage()
        self.assertEqual(usage.generations_used, 1)
        self.assertEqual(usage.tokens_used, self.reservation)


# ─────────────────────────────────────────────────────────────────────────────
# Layer 2: global 24h circuit breaker
# ─────────────────────────────────────────────────────────────────────────────
class GlobalCircuitBreakerTests(GuardTestCase):
    def test_usage_plus_reservation_exactly_at_limit_is_accepted(self):
        make_log(self.other_user, total=50000 - self.reservation)
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_one_token_over_limit_trips_the_breaker(self):
        make_log(self.other_user, total=50000 - self.reservation + 1)
        with self.assertRaises(GlobalDailyCapReached) as ctx:
            self.reserve()
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.get_codes(), "GLOBAL_DAILY_CAP_REACHED")
        self.assert_rejected_log("GLOBAL_DAILY_CAP_REACHED")
        self.assert_no_pending()

    def test_usage_of_every_user_is_summed(self):
        make_log(self.other_user, total=25000)
        make_log(UserFactory(), total=25000)
        with self.assertRaises(GlobalDailyCapReached):
            self.reserve()

    def test_logs_of_deleted_users_still_count(self):
        log = make_log(self.other_user, total=50000)
        self.other_user.delete()
        log.refresh_from_db()
        self.assertIsNone(log.user)
        with self.assertRaises(GlobalDailyCapReached):
            self.reserve()

    def test_log_just_inside_the_24h_window_counts(self):
        make_log(self.other_user, total=50000, age=timedelta(hours=23, minutes=59))
        with self.assertRaises(GlobalDailyCapReached):
            self.reserve()

    def test_log_older_than_24h_is_ignored(self):
        make_log(self.other_user, total=50000, age=timedelta(hours=24, minutes=1))
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_breaker_is_checked_before_the_user_quota(self):
        for _ in range(3):
            make_log(self.user, total=100)
        make_log(self.other_user, total=50000)
        with self.assertRaises(GlobalDailyCapReached):
            self.reserve()

    def test_retry_after_points_to_when_the_oldest_log_leaves_the_window(self):
        make_log(self.other_user, total=50000, age=timedelta(hours=23))
        with self.assertRaises(GlobalDailyCapReached) as ctx:
            self.reserve()
        self.assertTrue(3500 <= ctx.exception.retry_after <= 3600, ctx.exception.retry_after)


# ─────────────────────────────────────────────────────────────────────────────
# Layer 3: per-user 24h quota (tokens AND generations)
# ─────────────────────────────────────────────────────────────────────────────
class UserQuotaTests(GuardTestCase):
    def test_third_generation_is_allowed(self):
        make_log(self.user, total=100)
        make_log(self.user, total=100)
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_fourth_generation_is_rejected(self):
        for _ in range(3):
            make_log(self.user, total=100)
        with self.assertRaises(UserQuotaExceeded) as ctx:
            self.reserve()
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.get_codes(), "USER_QUOTA_EXCEEDED")
        self.assert_rejected_log("USER_QUOTA_EXCEEDED")
        self.assert_no_pending()

    def test_three_successive_reservations_then_rejection(self):
        for _ in range(3):
            self.reserve()
        with self.assertRaises(UserQuotaExceeded):
            self.reserve()

    def test_pending_invalid_output_and_truncated_count_as_generations(self):
        make_log(self.user, total=100, status=AIUsageStatus.PENDING)
        make_log(self.user, total=100, status=AIUsageStatus.INVALID_OUTPUT)
        make_log(self.user, total=100, status=AIUsageStatus.TRUNCATED)
        with self.assertRaises(UserQuotaExceeded):
            self.reserve()

    def test_provider_error_and_rejected_are_not_counted_as_generations(self):
        for _ in range(3):
            make_log(self.user, status=AIUsageStatus.PROVIDER_ERROR)
            make_log(self.user, status=AIUsageStatus.REJECTED)
        self.assertEqual(self.guard.get_user_usage().generations_used, 0)
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_tokens_just_under_the_limit_are_accepted(self):
        # Soft cap: allowed while used < limit; can overshoot by at most one call.
        make_log(self.user, total=4999)
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_tokens_at_the_limit_are_rejected(self):
        make_log(self.user, total=5000)
        with self.assertRaises(UserQuotaExceeded):
            self.reserve()

    def test_other_users_do_not_consume_my_quota(self):
        for _ in range(3):
            make_log(self.other_user, total=4000)
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_generations_older_than_24h_are_ignored(self):
        for _ in range(3):
            make_log(self.user, total=2000, age=timedelta(hours=24, minutes=1))
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_generation_just_inside_the_window_counts(self):
        make_log(self.user, total=100, age=timedelta(hours=23, minutes=59))
        make_log(self.user, total=100)
        make_log(self.user, total=100)
        with self.assertRaises(UserQuotaExceeded):
            self.reserve()

    def test_retry_after_uses_the_users_oldest_counted_log(self):
        make_log(self.user, status=AIUsageStatus.REJECTED, age=timedelta(hours=23, minutes=30))
        make_log(self.user, total=100, age=timedelta(hours=22))
        make_log(self.user, total=100)
        make_log(self.user, total=100)
        with self.assertRaises(UserQuotaExceeded) as ctx:
            self.reserve()
        # Oldest *counted* row is 22h old (the rejected one is ignored): ~2h left.
        self.assertTrue(7100 <= ctx.exception.retry_after <= 7200, ctx.exception.retry_after)


# ─────────────────────────────────────────────────────────────────────────────
# Stale pending reservations (crashed requests)
# ─────────────────────────────────────────────────────────────────────────────
class StalePendingTests(GuardTestCase):
    def test_pending_older_than_10_minutes_becomes_provider_error(self):
        stale = make_log(self.user, total=2400, status=AIUsageStatus.PENDING, age=timedelta(minutes=11))
        self.reserve()
        stale.refresh_from_db()
        self.assertEqual(stale.status, AIUsageStatus.PROVIDER_ERROR)
        self.assertEqual(stale.error_code, STALE_PENDING_ERROR_CODE)
        self.assertEqual(stale.total_tokens, 2400)  # reserved tokens are kept

    def test_stale_pendings_no_longer_count_as_generations(self):
        for _ in range(3):
            make_log(self.user, total=100, status=AIUsageStatus.PENDING, age=timedelta(minutes=11))
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_recent_pending_is_kept_and_counted(self):
        recent = make_log(self.user, total=100, status=AIUsageStatus.PENDING, age=timedelta(minutes=9))
        make_log(self.user, total=100)
        make_log(self.user, total=100)
        with self.assertRaises(UserQuotaExceeded):
            self.reserve()
        recent.refresh_from_db()
        self.assertEqual(recent.status, AIUsageStatus.PENDING)


# ─────────────────────────────────────────────────────────────────────────────
# Settlement: real usage + cost
# ─────────────────────────────────────────────────────────────────────────────
class SettleTests(GuardTestCase):
    def test_success_replaces_the_reservation_with_real_usage_and_cost(self):
        log = self.guard.settle(
            self.reserve(), status=AIUsageStatus.SUCCESS, prompt_tokens=900, completion_tokens=600
        )
        log.refresh_from_db()
        self.assertEqual(log.status, AIUsageStatus.SUCCESS)
        self.assertEqual(log.prompt_tokens, 900)
        self.assertEqual(log.completion_tokens, 600)
        self.assertEqual(log.total_tokens, 1500)
        # 900 × 0.25 / 1M + 600 × 2.00 / 1M
        self.assertEqual(log.estimated_cost_usd, Decimal("0.001425"))
        self.assertEqual(self.guard.get_user_usage().tokens_used, 1500)

    def test_cost_is_rounded_half_up_to_6_decimals(self):
        self.assertEqual(self.guard.estimate_cost(1, 0), Decimal("0.000000"))  # 0.00000025
        self.assertEqual(self.guard.estimate_cost(2, 0), Decimal("0.000001"))  # 0.0000005
        self.assertEqual(self.guard.estimate_cost(0, 0), Decimal("0.000000"))

    def test_cost_at_maximum_usage_fits_the_field(self):
        cost = self.guard.estimate_cost(1500, 1200)
        self.assertEqual(cost, Decimal("0.002775"))

    def test_provider_error_releases_the_reservation(self):
        log = self.guard.settle(self.reserve(), status=AIUsageStatus.PROVIDER_ERROR, error_code="AI_PROVIDER_ERROR")
        self.assertEqual(log.total_tokens, 0)
        self.assertEqual(log.error_code, "AI_PROVIDER_ERROR")
        usage = self.guard.get_user_usage()
        self.assertEqual((usage.tokens_used, usage.generations_used), (0, 0))

    def test_truncated_keeps_tokens_and_the_generation(self):
        self.guard.settle(
            self.reserve(), status=AIUsageStatus.TRUNCATED, prompt_tokens=800, completion_tokens=1200
        )
        usage = self.guard.get_user_usage()
        self.assertEqual((usage.tokens_used, usage.generations_used), (2000, 1))

    def test_settling_twice_is_refused(self):
        log = self.reserve()
        self.guard.settle(log, status=AIUsageStatus.SUCCESS, prompt_tokens=10, completion_tokens=10)
        with self.assertRaises(ValueError):
            self.guard.settle(log, status=AIUsageStatus.SUCCESS, prompt_tokens=10, completion_tokens=10)

    def test_settling_with_pending_or_rejected_status_is_refused(self):
        log = self.reserve()
        for status in (AIUsageStatus.PENDING, AIUsageStatus.REJECTED, "unknown"):
            with self.subTest(status=status), self.assertRaises(ValueError):
                self.guard.settle(log, status=status)

    def test_invalid_token_values_are_refused(self):
        log = self.reserve()
        for value in (-1, 1.5, True, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.guard.settle(log, status=AIUsageStatus.SUCCESS, prompt_tokens=value)

    def test_settling_another_users_log_is_refused(self):
        log = self.reserve(TokenBudgetGuard(self.other_user))
        with self.assertRaises(ValueError):
            self.guard.settle(log, status=AIUsageStatus.SUCCESS, prompt_tokens=1, completion_tokens=1)
        log.refresh_from_db()
        self.assertEqual(log.status, AIUsageStatus.PENDING)


# ─────────────────────────────────────────────────────────────────────────────
# Usage snapshot (GET /api/ai/quota/)
# ─────────────────────────────────────────────────────────────────────────────
class UsageSnapshotTests(GuardTestCase):
    def test_empty_usage(self):
        usage = self.guard.get_user_usage()
        self.assertEqual((usage.tokens_used, usage.generations_used), (0, 0))
        self.assertIsNone(usage.resets_at)

    def test_resets_at_is_oldest_counted_log_plus_24h(self):
        make_log(self.user, status=AIUsageStatus.REJECTED, age=timedelta(hours=5))
        oldest = make_log(self.user, total=100, age=timedelta(hours=3))
        make_log(self.user, total=100)
        oldest.refresh_from_db()
        self.assertEqual(self.guard.get_user_usage().resets_at, oldest.created_at + timedelta(hours=24))


# ─────────────────────────────────────────────────────────────────────────────
# Concurrency: the advisory lock serializes check + reservation
# ─────────────────────────────────────────────────────────────────────────────
@override_settings(**AI_SETTINGS)
class ConcurrentReservationTests(TransactionTestCase):
    def test_two_simultaneous_requests_cannot_both_pass_the_global_cap(self):
        users = [UserFactory(), UserFactory()]
        reservation = TokenBudgetGuard(users[0]).count_prompt_tokens(SYSTEM_PROMPT, USER_PROMPT) + 1200
        barrier = threading.Barrier(2)
        results = []

        def attempt(user):
            try:
                guard = TokenBudgetGuard(user)
                barrier.wait()
                guard.reserve(SYSTEM_PROMPT, USER_PROMPT)
                results.append("reserved")
            except GlobalDailyCapReached:
                results.append("rejected")
            finally:
                connection.close()

        # Room for one reservation, not two.
        with override_settings(AI_GLOBAL_DAILY_TOKEN_LIMIT=reservation + reservation // 2):
            threads = [threading.Thread(target=attempt, args=(u,)) for u in users]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

        self.assertCountEqual(results, ["reserved", "rejected"])
        self.assertEqual(AIUsageLog.objects.filter(status=AIUsageStatus.PENDING).count(), 1)
        self.assertEqual(AIUsageLog.objects.filter(status=AIUsageStatus.REJECTED).count(), 1)

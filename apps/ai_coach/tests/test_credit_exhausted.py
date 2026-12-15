from datetime import timedelta
from unittest import mock

import httpx2
import openai
from django.core import mail
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.ai_coach.choices import AIUsageStatus
from apps.ai_coach.exceptions import AIDisabled
from apps.ai_coach.llm_errors import is_insufficient_quota
from apps.ai_coach.models import AIUsageLog
from apps.ai_coach.tests.test_token_budget import (
    SYSTEM_PROMPT,
    USER_PROMPT,
    GuardTestCase,
    make_log,
)
from apps.ai_coach.token_budget import INSUFFICIENT_QUOTA_ERROR_CODE, TokenBudgetGuard

ADMIN = "admin@example.com"


def make_exhausted_log(user, age):
    """An INSUFFICIENT_QUOTA row as left by record_credit_exhausted, `age` ago."""
    log = make_log(user, status=AIUsageStatus.PROVIDER_ERROR, age=age)
    AIUsageLog.objects.filter(pk=log.pk).update(error_code=INSUFFICIENT_QUOTA_ERROR_CODE)
    return log


# ─────────────────────────────────────────────────────────────────────────────
# Guard: switch-off, settlement, admin alert
# ─────────────────────────────────────────────────────────────────────────────
@override_settings(AI_CREDIT_EXHAUSTED_COOLDOWN_MINUTES=30, ADMIN_EMAIL=ADMIN)
class CreditExhaustedTests(GuardTestCase):
    def record_exhausted(self, guard=None):
        guard = guard or self.guard
        log = self.reserve(guard)
        with self.captureOnCommitCallbacks(execute=True):
            return guard.record_credit_exhausted(log)

    def test_available_when_no_refusal_was_recorded(self):
        self.assertIsNone(self.guard.credit_exhausted_until())
        self.guard.ensure_enabled()  # does not raise

    def test_refusal_is_settled_as_provider_error_with_zero_tokens(self):
        log = self.record_exhausted()
        log.refresh_from_db()
        self.assertEqual(log.status, AIUsageStatus.PROVIDER_ERROR)
        self.assertEqual(log.error_code, INSUFFICIENT_QUOTA_ERROR_CODE)
        self.assertEqual(log.total_tokens, 0)
        usage = self.guard.get_user_usage()
        self.assertEqual((usage.tokens_used, usage.generations_used), (0, 0))

    def test_refusal_sends_one_admin_email(self):
        self.record_exhausted()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [ADMIN])
        self.assertIn("credit exhausted", mail.outbox[0].subject)
        self.assertIn("30 minutes", mail.outbox[0].body)

    def test_during_cooldown_reserve_raises_503_without_any_row(self):
        self.record_exhausted()
        rows = AIUsageLog.objects.count()
        with self.assertRaises(AIDisabled) as ctx:
            self.reserve()
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.get_codes(), "AI_DISABLED")
        self.assertTrue(1790 <= ctx.exception.retry_after <= 1800, ctx.exception.retry_after)
        self.assertEqual(AIUsageLog.objects.count(), rows)

    def test_switch_off_applies_to_every_user(self):
        self.record_exhausted()
        with self.assertRaises(AIDisabled):
            self.reserve(TokenBudgetGuard(self.other_user))

    def test_switch_off_is_checked_before_the_prompt_size(self):
        make_exhausted_log(self.user, age=timedelta(minutes=1))
        with self.assertRaises(AIDisabled):
            self.guard.reserve(SYSTEM_PROMPT, "squat " * 1600)

    def test_still_disabled_just_before_the_end_of_the_cooldown(self):
        make_exhausted_log(self.other_user, age=timedelta(minutes=29))
        with self.assertRaises(AIDisabled):
            self.reserve()

    def test_after_the_cooldown_the_next_request_probes_openai_again(self):
        make_exhausted_log(self.other_user, age=timedelta(minutes=31))
        self.assertIsNone(self.guard.credit_exhausted_until())
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_cooldown_length_comes_from_settings(self):
        make_exhausted_log(self.other_user, age=timedelta(minutes=6))
        with override_settings(AI_CREDIT_EXHAUSTED_COOLDOWN_MINUTES=5):
            self.assertEqual(self.reserve(TokenBudgetGuard(self.user)).status, AIUsageStatus.PENDING)

    def test_until_follows_the_latest_refusal(self):
        make_exhausted_log(self.other_user, age=timedelta(minutes=20))
        latest = make_exhausted_log(self.other_user, age=timedelta(minutes=5))
        latest.refresh_from_db()
        self.assertEqual(self.guard.credit_exhausted_until(), latest.created_at + timedelta(minutes=30))

    def test_other_provider_errors_do_not_disable_the_app(self):
        make_log(self.other_user, status=AIUsageStatus.PROVIDER_ERROR)
        AIUsageLog.objects.update(error_code="AI_PROVIDER_ERROR")
        self.assertEqual(self.reserve().status, AIUsageStatus.PENDING)

    def test_second_refusal_in_the_window_sends_no_second_email(self):
        # A request already in flight when the credit ran out (reserved before the first refusal).
        in_flight = self.reserve(TokenBudgetGuard(self.other_user))
        self.record_exhausted()
        with self.captureOnCommitCallbacks(execute=True):
            TokenBudgetGuard(self.other_user).record_credit_exhausted(in_flight)
        self.assertEqual(len(mail.outbox), 1)

    def test_refusal_after_the_cooldown_sends_a_new_email(self):
        make_exhausted_log(self.other_user, age=timedelta(minutes=31))
        self.record_exhausted()
        self.assertEqual(len(mail.outbox), 1)

    def test_no_admin_email_configured_is_not_an_error(self):
        with override_settings(ADMIN_EMAIL=None), self.assertLogs("apps.ai_coach.token_budget", "WARNING"):
            self.record_exhausted(TokenBudgetGuard(self.user))
        self.assertEqual(len(mail.outbox), 0)
        with self.assertRaises(AIDisabled):
            self.reserve()

    def test_email_failure_does_not_break_the_request(self):
        with (
            mock.patch("apps.ai_coach.token_budget.send_mail", side_effect=OSError("SMTP down")),
            self.assertLogs("apps.ai_coach.token_budget", "ERROR") as logs,
        ):
            log = self.record_exhausted()
        self.assertIn("credit-exhausted alert", logs.output[0])
        self.assertEqual(log.error_code, INSUFFICIENT_QUOTA_ERROR_CODE)

    def test_ensure_enabled_after_recording_raises_for_the_view(self):
        self.record_exhausted()
        with self.assertRaises(AIDisabled):
            self.guard.ensure_enabled()


# ─────────────────────────────────────────────────────────────────────────────
# Detection through the real OpenAI SDK (HTTP mocked, no network, no key)
# ─────────────────────────────────────────────────────────────────────────────
class InsufficientQuotaDetectionTests(SimpleTestCase):
    def call_openai(self, status_code, error_body):
        def handler(request):
            return httpx2.Response(status_code, json={"error": error_body})

        client = openai.OpenAI(
            api_key="sk-test",
            base_url="https://openai.test/v1",
            max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
        )
        try:
            client.responses.create(model="gpt-5.4-mini", input="ping")
        except openai.APIError as exc:
            return exc
        self.fail("The SDK did not raise")

    def test_insufficient_quota_429_is_detected(self):
        exc = self.call_openai(429, {
            "message": "You exceeded your current quota, please check your plan and billing details.",
            "type": "insufficient_quota",
            "param": None,
            "code": "insufficient_quota",
        })
        self.assertIsInstance(exc, openai.RateLimitError)
        self.assertTrue(is_insufficient_quota(exc))

    def test_ordinary_rate_limit_429_is_not_credit_exhaustion(self):
        exc = self.call_openai(429, {
            "message": "Rate limit reached for requests.",
            "type": "requests",
            "param": None,
            "code": "rate_limit_exceeded",
        })
        self.assertIsInstance(exc, openai.RateLimitError)
        self.assertFalse(is_insufficient_quota(exc))

    def test_server_error_is_not_credit_exhaustion(self):
        exc = self.call_openai(500, {"message": "Server error", "type": "server_error", "param": None, "code": None})
        self.assertFalse(is_insufficient_quota(exc))

    def test_other_exceptions_are_not_credit_exhaustion(self):
        self.assertFalse(is_insufficient_quota(ValueError("insufficient_quota")))

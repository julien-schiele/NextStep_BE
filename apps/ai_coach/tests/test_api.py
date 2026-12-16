"""
API integration tests of /api/ai/ (docs/v2-ai-coach-spec.md, sections 2, 6 and 9).

Real URLs, real DRF cycle (authentication → permission → throttles → view), real
TokenBudgetGuard and WorkoutGeneratorService; only the OpenAI client is mocked.
"""

import uuid
from datetime import timedelta

import openai
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.ai_coach.choices import AIUsageStatus
from apps.ai_coach.models import AIProgramDraft, AIUsageLog
from apps.ai_coach.tests.test_token_budget import make_log
from apps.ai_coach.tests.test_workout_generator import (
    INPUT_TOKENS,
    OUTPUT_TOKENS,
    GeneratorTestCase,
    http_error,
    workout_payload,
)
from apps.ai_coach.token_budget import INSUFFICIENT_QUOTA_ERROR_CODE
from apps.programs.choices import Focus, Level, ProgramSource
from apps.programs.models import Program
from apps.users.factories import UserFactory

QUOTA_URL = "/api/ai/quota/"
GENERATE_URL = "/api/ai/generate-program/"
SAVE_URL = "/api/ai/save-program/"
BODY = {"goal": Focus.GENERAL_FITNESS, "level": Level.BEGINNER, "sessions_per_cycle": 2, "cycles": 2}


class APITestCase(GeneratorTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()  # DRF throttle history lives in the cache
        self.addCleanup(cache.clear)
        self.api = self.client_for(self.user)
        self.other = UserFactory()

    @staticmethod
    def client_for(user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def generate(self, body=None, client=None, **headers):
        body = BODY if body is None else body
        return (client or self.api).post(GENERATE_URL, body, format="json", **headers)

    def generate_ok(self, **headers):
        self.respond(self.valid_payload())
        response = self.generate(**headers)
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def save(self, draft_id, client=None, **body):
        return (client or self.api).post(SAVE_URL, {"draft_id": str(draft_id), **body}, format="json")

    def assert_error(self, response, status_code, code):
        self.assertEqual(response.status_code, status_code, response.data)
        self.assertEqual(response.data["code"], code)
        self.assertTrue(str(response.data["detail"]))


# ─────────────────────────────────────────────────────────────────────────────
# Authentication: same permission class as program detail (IsAuthenticated)
# ─────────────────────────────────────────────────────────────────────────────
class AuthenticationTests(APITestCase):
    def test_anonymous_requests_get_401_and_consume_nothing(self):
        anonymous = APIClient()
        for method, url in (("get", QUOTA_URL), ("post", GENERATE_URL), ("post", SAVE_URL)):
            with self.subTest(url=url):
                response = getattr(anonymous, method)(url, BODY, format="json")
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.data["code"], "not_authenticated")
        self.assertFalse(AIUsageLog.objects.exists())
        self.client_mock.responses.create.assert_not_called()

    def test_invalid_jwt_gets_401(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")
        self.assertEqual(client.get(QUOTA_URL).status_code, 401)

    def test_real_jwt_access_token_is_accepted(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.user)}")
        self.assertEqual(client.get(QUOTA_URL).status_code, 200)

    @override_settings(CORS_ALLOWED_ORIGINS=["http://localhost:3000"])
    def test_cors_preflight_needs_no_auth(self):
        response = APIClient().options(
            GENERATE_URL,
            HTTP_ORIGIN="http://localhost:3000",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "http://localhost:3000")

    def test_methods_are_restricted(self):
        self.assertEqual(self.api.post(QUOTA_URL).status_code, 405)
        self.assertEqual(self.api.get(GENERATE_URL).status_code, 405)
        self.assertEqual(self.api.get(SAVE_URL).status_code, 405)


# ─────────────────────────────────────────────────────────────────────────────
# GET /api/ai/quota/
# ─────────────────────────────────────────────────────────────────────────────
class QuotaTests(APITestCase):
    def quota(self, client=None):
        response = (client or self.api).get(QUOTA_URL)
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_fresh_user(self):
        self.assertEqual(
            self.quota(),
            {
                "tokens_used": 0, "tokens_limit": 5000,
                "generations_used": 0, "generations_limit": 3,
                "can_generate": True, "blocking_reason": None, "resets_at": None,
            },
        )

    def test_counts_only_the_users_own_rows_in_the_window(self):
        oldest = make_log(self.user, status=AIUsageStatus.SUCCESS, total=1000, age=timedelta(hours=5))
        make_log(self.user, status=AIUsageStatus.INVALID_OUTPUT, total=500, age=timedelta(hours=1))
        make_log(self.user, status=AIUsageStatus.PROVIDER_ERROR, total=0, age=timedelta(hours=1))
        make_log(self.user, status=AIUsageStatus.SUCCESS, total=900, age=timedelta(hours=25))
        make_log(self.other, status=AIUsageStatus.SUCCESS, total=2000)
        data = self.quota()
        self.assertEqual((data["tokens_used"], data["generations_used"]), (1500, 2))
        oldest.refresh_from_db()
        expected = (oldest.created_at + timedelta(hours=24)).isoformat().replace("+00:00", "Z")
        self.assertEqual(data["resets_at"], expected)
        self.assertTrue(data["can_generate"])

    def test_reading_the_quota_writes_nothing(self):
        self.quota()
        self.quota()
        self.assertFalse(AIUsageLog.objects.exists())

    def test_user_quota_exceeded(self):
        for _ in range(3):
            make_log(self.user, status=AIUsageStatus.SUCCESS, total=100)
        data = self.quota()
        self.assertEqual((data["can_generate"], data["blocking_reason"]), (False, "USER_QUOTA_EXCEEDED"))
        self.assertTrue(self.quota(self.client_for(self.other))["can_generate"])

    def test_global_cap_is_reported_without_global_figures(self):
        make_log(self.other, status=AIUsageStatus.SUCCESS, total=49_000)
        data = self.quota()
        self.assertEqual(data["blocking_reason"], "GLOBAL_DAILY_CAP_REACHED")
        self.assertEqual(data["tokens_used"], 0)
        self.assertNotIn(49_000, data.values())

    def test_ai_disabled_takes_precedence(self):
        for _ in range(3):
            make_log(self.user, status=AIUsageStatus.SUCCESS, total=100)
        with override_settings(OPENAI_API_KEY=""):
            self.assertEqual(self.quota()["blocking_reason"], "AI_DISABLED")
        log = make_log(self.other, status=AIUsageStatus.PROVIDER_ERROR)
        AIUsageLog.objects.filter(pk=log.pk).update(error_code=INSUFFICIENT_QUOTA_ERROR_CODE)
        self.assertEqual(self.quota()["blocking_reason"], "AI_DISABLED")
        self.assertEqual(self.quota(self.client_for(self.other))["blocking_reason"], "AI_DISABLED")


# ─────────────────────────────────────────────────────────────────────────────
# POST /api/ai/generate-program/
# ─────────────────────────────────────────────────────────────────────────────
class GenerateTests(APITestCase):
    def test_success_returns_draft_preview_and_quota(self):
        response = self.generate_ok()
        data = response.data
        draft = AIProgramDraft.objects.get()
        self.assertEqual(data["draft_id"], draft.id)
        self.assertEqual(draft.user, self.user)
        self.assertEqual(draft.usage_log.status, AIUsageStatus.SUCCESS)
        self.assertEqual(draft.request_params, {**BODY, "notes": ""})
        self.assertAlmostEqual(draft.expires_at, timezone.now() + timedelta(hours=24), delta=timedelta(minutes=1))

        program = data["program"]
        self.assertEqual(program["name"], "Full body starter")
        self.assertEqual((program["focus"], program["level"], program["duration_days"]), (BODY["goal"], BODY["level"], 4))
        # Same expanded shape as GET /api/programs/{id}/, progression applied per cycle.
        content = program["content"]
        self.assertEqual((content["total_cycles"], content["sessions_per_cycles"], content["total_sessions"]), (2, 2, 4))
        first = content["cycles"][0]["sessions"][0]["sequences"][0][0]
        second_cycle = content["cycles"][1]["sessions"][0]["sequences"][0][0]
        self.assertEqual((first["slug"], first["value"], second_cycle["value"]), (self.reps[0].slug, 10, 12))
        self.assertEqual(first["name"], self.reps[0].safe_translation_getter("name"))

        self.assertEqual(
            data["usage"],
            {"prompt_tokens": INPUT_TOKENS, "completion_tokens": OUTPUT_TOKENS, "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS},
        )
        self.assertEqual(data["quota"]["generations_used"], 1)
        self.assertEqual(data["quota"]["tokens_used"], draft.usage_log.total_tokens)
        # Nothing is added to the user's programs until save.
        self.assertFalse(Program.objects.filter(owner=self.user).exists())

    def test_language_comes_from_accept_language(self):
        self.generate_ok(HTTP_ACCEPT_LANGUAGE="fr")
        self.assertEqual(AIProgramDraft.objects.get().language, "fr")
        self.assertIn("French", self.client_mock.responses.create.call_args.kwargs["input"])

    def test_body_validation(self):
        cases = {
            "unknown goal": {**BODY, "goal": "strength"},
            "unknown level": {**BODY, "level": "expert"},
            "zero sessions": {**BODY, "sessions_per_cycle": 0},
            "five cycles": {**BODY, "cycles": 5},
            "long notes": {**BODY, "notes": "x" * 201},
            "missing goal": {k: v for k, v in BODY.items() if k != "goal"},
        }
        for label, body in cases.items():
            with self.subTest(label):
                cache.clear()  # more requests than the 5/min burst throttle
                self.assertEqual(self.generate(body).status_code, 400)
        self.assertFalse(AIUsageLog.objects.exists())
        self.client_mock.responses.create.assert_not_called()

    def test_user_quota_exceeded_is_429_with_retry_after(self):
        for _ in range(3):
            make_log(self.user, status=AIUsageStatus.SUCCESS, total=100, age=timedelta(hours=1))
        response = self.generate()
        self.assert_error(response, 429, "USER_QUOTA_EXCEEDED")
        self.assertAlmostEqual(int(response["Retry-After"]), 23 * 3600, delta=60)
        self.client_mock.responses.create.assert_not_called()

    def test_fourth_generation_of_the_day_is_429(self):
        for _ in range(3):
            self.generate_ok()
        self.assert_error(self.generate(), 429, "USER_QUOTA_EXCEEDED")
        self.assertEqual(self.client_mock.responses.create.call_count, 3)

    def test_global_cap_is_429(self):
        make_log(self.other, status=AIUsageStatus.SUCCESS, total=49_000)
        response = self.generate()
        self.assert_error(response, 429, "GLOBAL_DAILY_CAP_REACHED")
        self.assertIn("Retry-After", response)

    def test_burst_throttle_is_429_throttled(self):
        # Throttles run before the view: 5 invalid bodies still count, the 6th is refused.
        for _ in range(5):
            self.assertEqual(self.generate({}).status_code, 400)
        response = self.generate()
        self.assert_error(response, 429, "THROTTLED")
        self.assertGreater(int(response["Retry-After"]), 0)
        # Per user: someone else is not affected.
        self.assertEqual(self.generate({}, client=self.client_for(self.other)).status_code, 400)

    def test_quota_and_save_are_not_throttled(self):
        for _ in range(12):
            self.assertEqual(self.api.get(QUOTA_URL).status_code, 200)
            self.assertEqual(self.save(uuid.uuid4()).status_code, 404)

    def test_service_errors_keep_their_status_and_code(self):
        cases = [
            ("not enough exercises", dict(body={**BODY, "level": Level.INTERMEDIATE}), 422, "NOT_ENOUGH_EXERCISES"),
            ("invalid output", dict(payload=workout_payload([[[("E01", 999)]], [[("E02", 10)]]])), 422, "AI_INVALID_OUTPUT"),
            ("truncated", dict(payload="{", status="incomplete", reason="max_output_tokens"), 502, "AI_OUTPUT_TRUNCATED"),
        ]
        for label, case, status_code, code in cases:
            with self.subTest(label):
                AIUsageLog.objects.all().delete()
                cache.clear()
                if "payload" in case:
                    payload = case.pop("payload")
                    self.respond(payload, **case)
                    case = {}
                self.assert_error(self.generate(case.get("body")), status_code, code)
        self.assertFalse(AIProgramDraft.objects.exists())

    def test_provider_error_is_502(self):
        self.client_mock.responses.create.side_effect = http_error(openai.InternalServerError, 500)
        with self.assertLogs("apps.ai_coach.services", "WARNING"):
            self.assert_error(self.generate(), 502, "AI_PROVIDER_ERROR")

    def test_credit_exhausted_is_503_for_everyone(self):
        self.client_mock.responses.create.side_effect = http_error(openai.RateLimitError, 429, "insufficient_quota")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.generate()
        self.assert_error(response, 503, "AI_DISABLED")
        self.assertIn("Retry-After", response)
        self.assert_error(self.generate(client=self.client_for(self.other)), 503, "AI_DISABLED")
        self.assertEqual(self.client_mock.responses.create.call_count, 1)

    @override_settings(OPENAI_API_KEY="")
    def test_empty_key_is_503(self):
        self.assert_error(self.generate(), 503, "AI_DISABLED")

    def test_error_detail_is_translated(self):
        for _ in range(3):
            make_log(self.user, status=AIUsageStatus.SUCCESS, total=100)
        response = self.generate(HTTP_ACCEPT_LANGUAGE="fr")
        self.assertEqual(response.data["code"], "USER_QUOTA_EXCEEDED")
        self.assertIn("quota", response.data["detail"])
        self.assertIn("Vous", response.data["detail"])


# ─────────────────────────────────────────────────────────────────────────────
# POST /api/ai/save-program/
# ─────────────────────────────────────────────────────────────────────────────
class SaveTests(APITestCase):
    def draft_id(self, **headers):
        return self.generate_ok(**headers).data["draft_id"]

    def test_creates_a_private_ai_program_for_the_user(self):
        response = self.save(self.draft_id())
        self.assertEqual(response.status_code, 201, response.data)
        program = Program.objects.get(pk=response.data["program_id"])
        self.assertEqual(program.owner, self.user)
        self.assertEqual(program.source, ProgramSource.AI)
        self.assertFalse(program.is_public)
        self.assertTrue(program.slug.startswith("ai_"))
        self.assertEqual(program.duration_days, 4)
        self.assertEqual(program.content["repeat"]["progression"][self.reps[0].slug]["increment"], 2)
        self.assertEqual(AIProgramDraft.objects.get().saved_program, program)

    def test_translations_in_generation_language_and_english(self):
        response = self.save(self.draft_id(HTTP_ACCEPT_LANGUAGE="fr"), name="Mon programme")
        program = Program.objects.get(pk=response.data["program_id"])
        self.assertEqual(set(program.get_available_languages()), {"fr", "en"})
        for language in ("fr", "en"):
            self.assertEqual(program.safe_translation_getter("name", language_code=language), "Mon programme")
            self.assertEqual(
                program.safe_translation_getter("realistic_if", language_code=language),
                ["You can train 3 times a week"],
            )

    def test_saved_program_is_visible_and_enrollable_only_by_its_owner(self):
        program_id = self.save(self.draft_id()).data["program_id"]
        other = self.client_for(self.other)
        self.assertEqual(self.api.get(f"/api/programs/{program_id}/").status_code, 200)
        self.assertEqual(other.get(f"/api/programs/{program_id}/").status_code, 404)
        self.assertEqual(other.post("/api/user-programs/", {"program": program_id}, format="json").status_code, 400)
        self.assertEqual(self.api.post("/api/user-programs/", {"program": program_id}, format="json").status_code, 201)

    def test_second_save_is_409_with_the_program_id(self):
        draft_id = self.draft_id()
        program_id = self.save(draft_id).data["program_id"]
        response = self.save(draft_id)
        self.assert_error(response, 409, "DRAFT_ALREADY_SAVED")
        self.assertEqual(response.data["program_id"], str(program_id))
        self.assertEqual(Program.objects.filter(owner=self.user).count(), 1)

    def test_expired_draft_is_410(self):
        draft_id = self.draft_id()
        AIProgramDraft.objects.filter(pk=draft_id).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assert_error(self.save(draft_id), 410, "DRAFT_EXPIRED")
        self.assertFalse(Program.objects.filter(owner=self.user).exists())

    def test_other_users_or_unknown_draft_is_404(self):
        draft_id = self.draft_id()
        self.assert_error(self.save(draft_id, client=self.client_for(self.other)), 404, "not_found")
        self.assert_error(self.save(uuid.uuid4()), 404, "not_found")
        self.assertFalse(Program.objects.exists())

    def test_body_validation(self):
        self.assertEqual(self.api.post(SAVE_URL, {}, format="json").status_code, 400)
        self.assertEqual(self.save("not-a-uuid").status_code, 400)
        self.assertEqual(self.save(uuid.uuid4(), name="x" * 201).status_code, 400)


# ─────────────────────────────────────────────────────────────────────────────
# No email to users: the only mail of the AI Coach is the admin credit alert
# ─────────────────────────────────────────────────────────────────────────────
@override_settings(ADMIN_EMAIL="admin@example.com")
class NoUserEmailTests(APITestCase):
    def test_full_flow_never_emails_users(self):
        from django.core import mail

        # generate + save + quota errors
        draft_id = self.generate_ok().data["draft_id"]
        self.assertEqual(self.save(draft_id).status_code, 201)
        for _ in range(3):
            make_log(self.user, status=AIUsageStatus.SUCCESS, total=100)
        self.assertEqual(self.generate().status_code, 429)
        self.assertEqual(len(mail.outbox), 0)

        # credit exhausted: one alert, to the admin only
        self.client_mock.responses.create.side_effect = http_error(openai.RateLimitError, 429, "insufficient_quota")
        with self.captureOnCommitCallbacks(execute=True):
            self.generate(client=self.client_for(self.other))
        recipients = {address for message in mail.outbox for address in message.to + message.cc + message.bcc}
        self.assertEqual(recipients, {"admin@example.com"})
        self.assertNotIn(self.user.email, recipients)
        self.assertNotIn(self.other.email, recipients)

from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import path
from django.utils import translation
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.ai_coach.exceptions import AIThrottled, UserQuotaExceeded
from apps.ai_coach.throttles import AIGenerationThrottleMixin
from apps.users.factories import UserFactory


# Test-only views: real DRF request cycle (authentication → permissions → throttles).
class GenerateLikeView(AIGenerationThrottleMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        return Response({"ok": True})


class UnthrottledView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        return Response({"ok": True})


class QuotaErrorView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        raise UserQuotaExceeded(retry_after=120)


urlpatterns = [
    path("generate/", GenerateLikeView.as_view()),
    path("unthrottled/", UnthrottledView.as_view()),
    path("quota-error/", QuotaErrorView.as_view()),
]

MINUTE = 60
HOUR = 3600


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@override_settings(ROOT_URLCONF="apps.ai_coach.tests.test_throttling")
class ThrottleTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.clock = FakeClock()
        patcher = mock.patch.object(SimpleRateThrottle, "timer", new=staticmethod(self.clock))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = UserFactory()
        self.client = self.client_for(self.user)

    @staticmethod
    def client_for(user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def generate(self, client=None, **extra):
        return (client or self.client).post("/generate/", **extra)

    def generate_n(self, n, client=None):
        for i in range(n):
            response = self.generate(client)
            self.assertEqual(response.status_code, 200, f"request {i + 1}")


# ─────────────────────────────────────────────────────────────────────────────
# Burst: 5 requests / minute
# ─────────────────────────────────────────────────────────────────────────────
class BurstThrottleTests(ThrottleTestCase):
    def test_five_requests_in_a_minute_are_allowed(self):
        self.generate_n(5)

    def test_sixth_request_in_a_minute_is_throttled(self):
        self.generate_n(5)
        response = self.generate()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Retry-After"], "60")
        self.assertIn("60 seconds", response.data["detail"])

    def test_minute_window_slides(self):
        self.generate_n(5)
        self.clock.advance(MINUTE + 1)
        self.assertEqual(self.generate().status_code, 200)

    def test_still_throttled_just_before_the_minute_ends(self):
        self.generate_n(5)
        self.clock.advance(MINUTE - 1)
        response = self.generate()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Retry-After"], "1")


# ─────────────────────────────────────────────────────────────────────────────
# Sustained: 10 requests / hour
# ─────────────────────────────────────────────────────────────────────────────
class SustainedThrottleTests(ThrottleTestCase):
    def spend_ten_in_two_bursts(self):
        self.generate_n(5)
        self.clock.advance(MINUTE + 1)
        self.generate_n(5)
        self.clock.advance(MINUTE + 1)

    def test_eleventh_request_in_an_hour_is_throttled(self):
        self.spend_ten_in_two_bursts()
        response = self.generate()
        self.assertEqual(response.status_code, 429)
        # A slot frees when the oldest request of the hour (made 122 s ago) leaves it: 3600 - 122.
        self.assertEqual(response["Retry-After"], "3478")

    def test_allowed_again_once_the_hour_has_passed(self):
        self.spend_ten_in_two_bursts()
        self.clock.advance(HOUR)
        self.assertEqual(self.generate().status_code, 200)

    def test_both_limits_apply_together(self):
        # 10 requests spread over 10 minutes never trip the burst limit, but trip the hourly one.
        for _ in range(10):
            self.assertEqual(self.generate().status_code, 200)
            self.clock.advance(MINUTE)
        self.assertEqual(self.generate().status_code, 429)


# ─────────────────────────────────────────────────────────────────────────────
# Scope of the throttle
# ─────────────────────────────────────────────────────────────────────────────
class ThrottleScopeTests(ThrottleTestCase):
    def test_each_user_has_their_own_budget(self):
        self.generate_n(5)
        self.assertEqual(self.generate().status_code, 429)
        self.generate_n(5, client=self.client_for(UserFactory()))

    def test_anonymous_requests_get_401_and_consume_nothing(self):
        anonymous = APIClient()
        for _ in range(7):
            self.assertEqual(anonymous.post("/generate/").status_code, 401)
        self.generate_n(5)

    def test_options_preflight_is_never_throttled_nor_counted(self):
        for _ in range(10):
            self.assertEqual(self.client.options("/generate/").status_code, 200)
        self.generate_n(5)
        self.assertEqual(self.client.options("/generate/").status_code, 200)
        self.assertEqual(self.generate().status_code, 429)

    def test_views_without_the_mixin_are_not_throttled(self):
        self.generate_n(5)
        for _ in range(20):
            self.assertEqual(self.client.post("/unthrottled/").status_code, 200)

    def test_history_lives_in_the_shared_database_cache(self):
        self.generate()
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM django_cache")
            self.assertGreater(cursor.fetchone()[0], 0)


# ─────────────────────────────────────────────────────────────────────────────
# Response: translated detail, code, Retry-After
# ─────────────────────────────────────────────────────────────────────────────
class ThrottleResponseTests(ThrottleTestCase):
    def test_detail_is_translated_from_accept_language(self):
        self.generate_n(5)
        expected = {
            "en": "Too many AI requests. Please try again in 60 seconds.",
            "fr": "Trop de requêtes IA. Réessayez dans 60 secondes.",
            "es": "Demasiadas solicitudes de IA. Inténtalo de nuevo en 60 segundos.",
        }
        for lang, detail in expected.items():
            with self.subTest(lang=lang):
                response = self.generate(HTTP_ACCEPT_LANGUAGE=lang)
                self.assertEqual(response.data["detail"], detail)

    def test_ai_errors_with_retry_after_set_the_header(self):
        response = self.client.post("/quota-error/")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Retry-After"], "120")


class AIThrottledTests(SimpleTestCase):
    def test_code_and_status(self):
        exc = AIThrottled(wait=12.2)
        self.assertEqual(exc.status_code, 429)
        self.assertEqual(exc.get_codes(), "THROTTLED")
        self.assertEqual(exc.wait, 13)  # rounded up, like DRF

    def test_singular_and_plural(self):
        with translation.override("fr"):
            self.assertEqual(str(AIThrottled(wait=1).detail), "Trop de requêtes IA. Réessayez dans 1 seconde.")
            self.assertEqual(str(AIThrottled(wait=2).detail), "Trop de requêtes IA. Réessayez dans 2 secondes.")

    def test_without_wait(self):
        exc = AIThrottled()
        self.assertIsNone(exc.wait)
        self.assertEqual(str(exc.detail), "Too many AI requests. Please try again later.")


class ThrottleSettingsTests(SimpleTestCase):
    def test_rates_match_the_spec(self):
        self.assertEqual(
            api_settings.DEFAULT_THROTTLE_RATES,
            {"ai_burst": "5/min", "ai_sustained": "10/hour"},
        )

    def test_default_cache_is_shared_across_workers(self):
        self.assertEqual(
            settings.CACHES["default"]["BACKEND"],
            "django.core.cache.backends.db.DatabaseCache",
        )

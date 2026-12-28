"""
Demo accounts (decision D1): 50 generations / 24h per demo account, their own token
limits and their own global pool, and their AI programs purged by the full demo seed.
"""

from io import StringIO

from django.core.management import call_command
from django.test import override_settings

from apps.ai_coach.choices import AIUsageStatus
from apps.ai_coach.exceptions import GlobalDailyCapReached, UserQuotaExceeded
from apps.ai_coach.models import AIUsageLog
from apps.ai_coach.tests.test_api import QUOTA_URL, APITestCase
from apps.ai_coach.tests.test_token_budget import SYSTEM_PROMPT, USER_PROMPT, GuardTestCase, make_log
from apps.ai_coach.token_budget import TokenBudgetGuard
from apps.programs.choices import ProgramSource
from apps.programs.models import Program
from apps.programs.tests.factories import ProgramFactory
from apps.tracking.models import UserProgram
from apps.users.factories import UserFactory
from apps.users.models import User

DEMO_SETTINGS = dict(
    AI_DEMO_USER_DAILY_TOKEN_LIMIT=100_000,
    AI_DEMO_USER_DAILY_MAX_GENERATIONS=50,
    AI_DEMO_GLOBAL_DAILY_TOKEN_LIMIT=100_000,
)


def demo_user(n=1):
    return User.objects.filter(email=f"demo{n}@nextstep.com").first() or UserFactory(email=f"demo{n}@nextstep.com")


@override_settings(**DEMO_SETTINGS)
class DemoQuotaTests(GuardTestCase):
    def setUp(self):
        super().setUp()
        self.demo = demo_user()
        self.demo_guard = TokenBudgetGuard(self.demo)

    def test_demo_limits(self):
        self.assertTrue(self.demo_guard.is_demo)
        self.assertEqual(
            (self.demo_guard.user_max_generations, self.demo_guard.user_token_limit, self.demo_guard.global_token_limit),
            (50, 100_000, 100_000),
        )
        self.assertFalse(self.guard.is_demo)
        self.assertEqual(self.guard.user_max_generations, 3)

    def test_demo_account_can_go_past_three_generations(self):
        for _ in range(49):
            make_log(self.demo, total=1500)
        self.demo_guard.reserve(SYSTEM_PROMPT, USER_PROMPT)  # 50th
        with self.assertRaises(UserQuotaExceeded):
            self.demo_guard.reserve(SYSTEM_PROMPT, USER_PROMPT)  # 51st

    @override_settings(AI_DEMO_GLOBAL_DAILY_TOKEN_LIMIT=300_000)
    def test_demo_token_limit(self):
        make_log(self.demo, total=100_000)
        with self.assertRaises(UserQuotaExceeded):
            TokenBudgetGuard(self.demo).reserve(SYSTEM_PROMPT, USER_PROMPT)
        TokenBudgetGuard(demo_user(2)).reserve(SYSTEM_PROMPT, USER_PROMPT)  # per account

    def test_demo_usage_never_blocks_real_users(self):
        for n in (1, 2, 3):
            make_log(demo_user(n), total=33_000)  # demo pool almost full
        self.reserve()  # real user: unaffected
        with self.assertRaises(GlobalDailyCapReached):
            TokenBudgetGuard(demo_user(2)).reserve(SYSTEM_PROMPT, USER_PROMPT)

    def test_real_users_usage_never_blocks_demo_accounts(self):
        make_log(self.other_user, total=49_500)
        with self.assertRaises(GlobalDailyCapReached):
            self.reserve()
        self.demo_guard.reserve(SYSTEM_PROMPT, USER_PROMPT)

    def test_deleted_accounts_rows_stay_in_the_real_users_pool(self):
        make_log(None, total=49_500)
        with self.assertRaises(GlobalDailyCapReached):
            self.reserve()
        self.demo_guard.reserve(SYSTEM_PROMPT, USER_PROMPT)


@override_settings(**DEMO_SETTINGS)
class DemoQuotaEndpointTests(APITestCase):
    def test_quota_shows_the_demo_limits(self):
        demo = demo_user()
        for _ in range(3):
            make_log(demo, total=1500)
        data = self.client_for(demo).get(QUOTA_URL).data
        self.assertEqual((data["generations_limit"], data["tokens_limit"]), (50, 100_000))
        self.assertEqual((data["generations_used"], data["can_generate"]), (3, True))

    def test_demo_account_can_generate_a_fourth_time(self):
        demo = self.client_for(demo_user())
        for _ in range(4):
            self.respond(self.valid_payload())
            self.assertEqual(self.generate(client=demo).status_code, 200)


class DemoSeedPurgeTests(GuardTestCase):
    def setUp(self):
        super().setUp()
        ProgramFactory(is_public=True)
        self.out = StringIO()
        call_command("seed_demo_data", stdout=self.out)
        self.demo = demo_user()
        self.demo_ai = ProgramFactory(owner=self.demo, source=ProgramSource.AI, is_public=False)
        UserProgram.objects.filter(user=self.demo).delete()
        UserProgram.objects.create(user=self.demo, program=self.demo_ai)
        self.real_ai = ProgramFactory(owner=self.user, source=ProgramSource.AI, is_public=False)
        make_log(self.demo, total=1500)

    def test_full_seed_deletes_demo_ai_programs_only(self):
        call_command("seed_demo_data", stdout=self.out)
        self.assertFalse(Program.objects.filter(pk=self.demo_ai.pk).exists())
        self.assertTrue(Program.objects.filter(pk=self.real_ai.pk).exists())
        # Demo users are re-enrolled in a catalog program; usage logs are kept.
        self.assertEqual(UserProgram.objects.get(user=self.demo).program.source, ProgramSource.CATALOG)
        self.assertEqual(AIUsageLog.objects.filter(user=self.demo, status=AIUsageStatus.SUCCESS).count(), 1)

    def test_tracking_only_seed_keeps_them(self):
        call_command("seed_demo_data", "--tracking-only", stdout=self.out)
        self.assertTrue(Program.objects.filter(pk=self.demo_ai.pk).exists())

    def test_seed_never_enrolls_demo_users_in_private_programs(self):
        Program.objects.filter(is_public=True).update(is_public=False)
        call_command("seed_demo_data", "--tracking-only", stdout=self.out)
        for user_program in UserProgram.objects.filter(user__email__startswith="demo"):
            self.assertEqual(user_program.program.source, ProgramSource.CATALOG)

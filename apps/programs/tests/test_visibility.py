"""P3 (Program.owner/source + visibility) and P4 (enrollment + filters) of docs/v2-ai-coach-spec.md."""

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from apps.programs.choices import Level, ProgramSource
from apps.programs.models import Program
from apps.tracking.models import UserProgram
from apps.users.factories import UserFactory

from .factories import ProgramFactory


class VisibilityTestCase(APITestCase):
    def setUp(self):
        self.me = UserFactory()
        self.other = UserFactory()
        self.public = ProgramFactory(is_public=True)
        self.mine = ProgramFactory(is_public=False, owner=self.me, source=ProgramSource.AI)
        self.others = ProgramFactory(is_public=False, owner=self.other, source=ProgramSource.AI)
        # Unpublished catalog program (no owner): visible to nobody, as before.
        self.unpublished = ProgramFactory(is_public=False)
        self.client = APIClient()
        self.client.force_authenticate(self.me)

    def detail(self, program, client=None):
        return (client or self.client).get(reverse("program-detail", args=[program.id]))


class ProgramModelTests(VisibilityTestCase):
    def test_defaults_are_catalog_without_owner(self):
        self.assertEqual(self.public.source, ProgramSource.CATALOG)
        self.assertIsNone(self.public.owner)

    def test_visible_to_owner(self):
        self.assertEqual(
            set(Program.objects.visible_to(self.me)), {self.public, self.mine}
        )

    def test_visible_to_anonymous_or_none(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertEqual(set(Program.objects.visible_to(AnonymousUser())), {self.public})
        self.assertEqual(set(Program.objects.visible_to(None)), {self.public})

    def test_visible_to_keeps_translations_queryset(self):
        # Still a parler queryset: language helpers keep working.
        self.assertTrue(hasattr(Program.objects.visible_to(self.me), "language"))

    def test_deleting_the_owner_deletes_their_programs(self):
        self.me.delete()
        self.assertFalse(Program.objects.filter(pk=self.mine.pk).exists())
        self.assertTrue(Program.objects.filter(pk=self.public.pk).exists())


class ProgramEndpointTests(VisibilityTestCase):
    def test_list_shows_public_and_own_programs_only(self):
        response = self.client.get(reverse("program-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {p["id"] for p in response.data}
        self.assertEqual(ids, {str(self.public.id), str(self.mine.id)})

    def test_owner_can_open_their_private_program(self):
        response = self.detail(self.mine)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["source"], ProgramSource.AI)

    def test_other_users_private_program_is_404(self):
        self.assertEqual(self.detail(self.others).status_code, status.HTTP_404_NOT_FOUND)

    def test_unpublished_catalog_program_stays_404(self):
        self.assertEqual(self.detail(self.unpublished).status_code, status.HTTP_404_NOT_FOUND)

    def test_anonymous_still_gets_401(self):
        self.assertEqual(self.detail(self.public, APIClient()).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_source_is_exposed_and_read_only_in_list(self):
        response = self.client.get(reverse("program-list"))
        sources = {p["id"]: p["source"] for p in response.data}
        self.assertEqual(sources[str(self.public.id)], ProgramSource.CATALOG)
        self.assertEqual(sources[str(self.mine.id)], ProgramSource.AI)


class EnrollmentTests(VisibilityTestCase):
    def enroll(self, program):
        return self.client.post(reverse("user-program-list"), {"program": str(program.id)})

    def test_can_enroll_in_a_public_program(self):
        self.assertEqual(self.enroll(self.public).status_code, status.HTTP_201_CREATED)

    def test_can_enroll_in_own_private_program(self):
        self.assertEqual(self.enroll(self.mine).status_code, status.HTTP_201_CREATED)

    def test_cannot_enroll_in_another_users_private_program(self):
        response = self.enroll(self.others)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("program", response.data)
        self.assertFalse(UserProgram.objects.filter(user=self.me).exists())

    def test_cannot_enroll_in_an_unpublished_catalog_program(self):
        self.assertEqual(self.enroll(self.unpublished).status_code, status.HTTP_400_BAD_REQUEST)


class ProgramFiltersVisibilityTests(APITestCase):
    def setUp(self):
        Program.objects.all().delete()
        self.me = UserFactory()
        self.other = UserFactory()
        ProgramFactory(is_public=True, level=Level.BEGINNER)
        ProgramFactory(is_public=False, owner=self.other, level=Level.ADVANCED, source=ProgramSource.AI)
        ProgramFactory(is_public=False, owner=self.me, level=Level.INTERMEDIATE, source=ProgramSource.AI)
        self.url = reverse("program-filters")

    def levels(self, client):
        return {item["value"] for item in client.get(self.url).data["level"]}

    def test_anonymous_sees_only_public_values(self):
        self.assertEqual(self.levels(APIClient()), {Level.BEGINNER})

    def test_user_sees_public_and_own_values_but_not_others(self):
        client = APIClient()
        client.force_authenticate(self.me)
        self.assertEqual(self.levels(client), {Level.BEGINNER, Level.INTERMEDIATE})

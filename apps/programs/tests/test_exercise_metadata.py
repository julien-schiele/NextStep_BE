"""P1 (goals/levels on Exercise) and P2 (climbing_wall → climbing_gym) of docs/v2-ai-coach-spec.md."""

import itertools
import json
import tempfile
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from apps.programs.choices import Focus, Level, PracticeZone
from apps.programs.models import Exercise, Program

FIXTURES = Path(settings.BASE_DIR) / "apps" / "programs" / "fixtures"
MIN_CATALOG_EXERCISES = 4  # spec 4.1: fewer → NOT_ENOUGH_EXERCISES


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class ExerciseFixtureTests(SimpleTestCase):
    """The shipped exercises.json itself (no database)."""

    def setUp(self):
        self.exercises = load_fixture("exercises.json")

    def test_no_climbing_wall_left(self):
        zones = {e["practice_zone"] for e in self.exercises}
        self.assertNotIn("climbing_wall", zones)
        self.assertLessEqual(zones, set(PracticeZone.values))

    def test_every_exercise_has_valid_goals_and_levels(self):
        for e in self.exercises:
            name = e["translations"]["en"]["name"]
            with self.subTest(exercise=name):
                self.assertTrue(e["goals"])
                self.assertTrue(e["levels"])
                self.assertLessEqual(set(e["goals"]), set(Focus.values))
                self.assertLessEqual(set(e["levels"]), set(Level.values))

    def test_every_goal_and_level_combination_has_enough_exercises(self):
        for goal, level in itertools.product(Focus.values, Level.values):
            count = sum(1 for e in self.exercises if goal in e["goals"] and level in e["levels"])
            with self.subTest(goal=goal, level=level):
                self.assertGreaterEqual(count, MIN_CATALOG_EXERCISES)


class FixtureImportTests(TestCase):
    """The real fixtures go through the same commands as entrypoint.sh."""

    def run_command(self, name, fixture):
        out, err = StringIO(), StringIO()
        call_command(name, str(FIXTURES / fixture), stdout=out, stderr=err)
        # These commands report failures on stderr instead of raising.
        self.assertEqual(err.getvalue(), "", f"{name} {fixture} failed")
        return out.getvalue()

    def test_exercises_then_programs_import_cleanly(self):
        self.run_command("upsert_exercises", "exercises.json")
        self.assertEqual(Exercise.objects.count(), len(load_fixture("exercises.json")))
        # Programs reference exercises by slug and are validated on save().
        self.run_command("upsert_programs", "climbing_programs.json")
        self.run_command("upsert_programs", "fitness_programs.json")
        self.assertTrue(Program.objects.exists())

    def test_goals_and_levels_are_imported(self):
        self.run_command("upsert_exercises", "exercises.json")
        pull_up = Exercise.objects.get(slug="pull_up")
        self.assertEqual(sorted(pull_up.goals), sorted([Focus.GENERAL_FITNESS, Focus.CLIMBING_PERFORMANCE]))
        self.assertEqual(sorted(pull_up.levels), sorted([Level.INTERMEDIATE, Level.ADVANCED]))
        self.assertEqual(Exercise.objects.get(slug="dyno").practice_zone, PracticeZone.CLIMBING_GYM)

    def test_reimport_updates_goals_and_levels(self):
        self.run_command("upsert_exercises", "exercises.json")
        Exercise.objects.filter(slug="pull_up").update(goals=[], levels=[])
        self.run_command("upsert_exercises", "exercises.json")
        self.assertTrue(Exercise.objects.get(slug="pull_up").levels)

    def test_unknown_goal_is_rejected_and_nothing_is_saved(self):
        item = load_fixture("exercises.json")[0]
        item["goals"] = ["general_fitness", "yoga"]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump([item], f)
        self.addCleanup(Path(f.name).unlink)
        err = StringIO()
        call_command("upsert_exercises", f.name, stdout=StringIO(), stderr=err)
        self.assertIn("unknown goals ['yoga']", err.getvalue())
        self.assertFalse(Exercise.objects.exists())


class ExercisePrefilterTests(TestCase):
    """The SQL grounding query of spec 4.1 on the real catalog."""

    def setUp(self):
        call_command(
            "upsert_exercises", str(FIXTURES / "exercises.json"), stdout=StringIO(), stderr=StringIO()
        )

    def prefilter(self, goal, level):
        return set(
            Exercise.objects.filter(goals__contains=[goal], levels__contains=[level])
            .values_list("slug", flat=True)
        )

    def test_beginner_fitness_excludes_advanced_climbing(self):
        slugs = self.prefilter(Focus.GENERAL_FITNESS, Level.BEGINNER)
        self.assertIn("push_up", slugs)
        self.assertIn("glute_bridge", slugs)
        self.assertNotIn("pull_up", slugs)  # intermediate+
        self.assertNotIn("dyno", slugs)  # climbing only

    def test_advanced_climbing_includes_limit_boulder_not_beginner_only(self):
        slugs = self.prefilter(Focus.CLIMBING_PERFORMANCE, Level.ADVANCED)
        self.assertIn("limit_boulder", slugs)
        self.assertNotIn("easy_traverse", slugs)  # beginner/intermediate only
        self.assertNotIn("mountain_climber", slugs)  # fitness only

    def test_new_exercise_defaults_to_empty_lists_and_is_never_selected(self):
        exercise = Exercise.objects.create(slug="untagged")
        self.assertEqual((exercise.goals, exercise.levels), ([], []))
        self.assertNotIn("untagged", self.prefilter(Focus.GENERAL_FITNESS, Level.BEGINNER))

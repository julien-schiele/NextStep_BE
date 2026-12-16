"""
WorkoutGeneratorService: turns a goal / level / frequency request into a validated
`Program.content` workout (docs/v2-ai-coach-spec.md, section 4).

    result = WorkoutGeneratorService(user, language="fr").generate(
        WorkoutRequest(goal="general_fitness", level="beginner", sessions_per_cycle=3, cycles=2)
    )
    result.program      # unsaved Program (owner, source=ai, private), content validated
    result.usage_log    # AIUsageLog settled as success

Pipeline: API key check → SQL grounding (4.1) → TokenBudgetGuard.reserve (L4, L2, L3)
→ one OpenAI call (llm.py) → validation (4.2, 4.3) → settle. Every failure raises an
AIServiceError (exceptions.py) after the usage log is settled, so tokens are never lost
and a pending reservation never outlives the request.
"""

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import timedelta

import openai
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone, translation
from rest_framework.exceptions import NotFound

from apps.programs.choices import Focus, Level, ProgramSource
from apps.programs.models import Exercise, Program
from apps.programs.services.program_validator import ProgramDataValidator

from . import llm
from .choices import AIUsageStatus
from .exceptions import (
    AIDisabled,
    AIInvalidOutput,
    AIOutputTruncated,
    AIProviderError,
    DraftAlreadySaved,
    DraftExpired,
    NotEnoughExercises,
)
from .llm_errors import is_insufficient_quota
from .models import AIProgramDraft, AIUsageLog
from .prompt import (
    CONDITION_MAX_LENGTH,
    CONDITIONS_MAX_ITEMS,
    DESCRIPTION_MAX_LENGTH,
    FOCUS_AXES_BOUNDS,
    INCREMENT_BOUNDS,
    MAX_ITEMS_PER_SEQUENCE,
    MAX_PROGRESSIONS,
    MAX_SEQUENCES_PER_SESSION,
    NAME_MAX_LENGTH,
    NOTES_MAX_LENGTH,
    SYSTEM_PROMPT,
    VALUE_BOUNDS,
    CatalogEntry,
    build_catalog,
    build_user_prompt,
)
from .schemas import AIWorkout, build_workout_schema
from .token_budget import TokenBudgetGuard

logger = logging.getLogger(__name__)

SESSIONS_PER_CYCLE_BOUNDS = (1, 4)
CYCLES_BOUNDS = (1, 4)
CONTENT_VERSION = 1
AI_SLUG_PREFIX = "ai_"

# AIUsageLog.error_code values (no prompt or output text is ever stored).
NOT_ENOUGH_EXERCISES = "NOT_ENOUGH_EXERCISES"
OUTPUT_TRUNCATED = "OUTPUT_TRUNCATED"
REFUSAL = "REFUSAL"
PARSE_ERROR = "PARSE_ERROR"
UNKNOWN_EXERCISE_ID = "UNKNOWN_EXERCISE_ID"
EXERCISE_NOT_FOUND = "EXERCISE_NOT_FOUND"
OUT_OF_BOUNDS = "OUT_OF_BOUNDS"
CONTENT_INVALID = "CONTENT_INVALID"


@dataclass(frozen=True)
class WorkoutRequest:
    """Already validated by the API serializer; checked again so the service is safe alone."""

    goal: str
    level: str
    sessions_per_cycle: int
    cycles: int
    notes: str = ""

    def __post_init__(self):
        if self.goal not in Focus.values:
            raise ValueError(f"Unknown goal {self.goal!r}.")
        if self.level not in Level.values:
            raise ValueError(f"Unknown level {self.level!r}.")
        for name, (low, high) in (
            ("sessions_per_cycle", SESSIONS_PER_CYCLE_BOUNDS),
            ("cycles", CYCLES_BOUNDS),
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                raise ValueError(f"{name} must be an integer in {low}-{high}, got {value!r}.")
        if len(self.notes or "") > NOTES_MAX_LENGTH:
            raise ValueError(f"notes must be at most {NOTES_MAX_LENGTH} characters.")


@dataclass(frozen=True)
class GeneratedWorkout:
    program: Program  # unsaved; translations set in the request language
    usage_log: AIUsageLog

    @property
    def content(self) -> dict:
        return self.program.content


class _InvalidOutput(Exception):
    def __init__(self, error_code: str):
        super().__init__(error_code)
        self.error_code = error_code


class WorkoutGeneratorService:
    def __init__(self, user, language: str | None = None):
        self.user = user
        self.language = (language or translation.get_language() or "en").split("-")[0]
        self.guard = TokenBudgetGuard(user)

    def generate(self, request: WorkoutRequest) -> GeneratedWorkout:
        if not settings.OPENAI_API_KEY:
            raise AIDisabled()
        # Before grounding, so a known credit outage writes no rejected row (spec 4.4).
        self.guard.ensure_enabled()

        catalog = build_catalog(request.goal, request.level, self.language)
        if len(catalog) < settings.AI_MIN_CATALOG_EXERCISES:
            self.guard.log_rejection(NOT_ENOUGH_EXERCISES)
            raise NotEnoughExercises()

        user_prompt = build_user_prompt(
            goal=request.goal,
            level=request.level,
            sessions_per_cycle=request.sessions_per_cycle,
            cycles=request.cycles,
            notes=request.notes,
            language=self.language,
            catalog=catalog,
        )
        log = self.guard.reserve(SYSTEM_PROMPT, user_prompt)  # L4, L2, L3

        result = self._call_model(log, user_prompt, catalog)
        tokens = {
            "prompt_tokens": result.input_tokens,
            "completion_tokens": result.output_tokens,
        }
        if result.truncated:
            self.guard.settle(log, status=AIUsageStatus.TRUNCATED, error_code=OUTPUT_TRUNCATED, **tokens)
            raise AIOutputTruncated()

        try:
            if result.refused:
                raise _InvalidOutput(REFUSAL)
            if result.parsed is None:
                raise _InvalidOutput(PARSE_ERROR)
            program = self._build_program(request, result.parsed, catalog)
        except _InvalidOutput as invalid:
            self.guard.settle(
                log, status=AIUsageStatus.INVALID_OUTPUT, error_code=invalid.error_code, **tokens
            )
            raise AIInvalidOutput() from None

        log = self.guard.settle(log, status=AIUsageStatus.SUCCESS, **tokens)
        return GeneratedWorkout(program=program, usage_log=log)

    # ----------------- MODEL CALL -----------------

    def _call_model(self, log: AIUsageLog, user_prompt: str, catalog: list[CatalogEntry]):
        try:
            return llm.generate_structured(
                system_prompt=SYSTEM_PROMPT,
                user_prompt=user_prompt,
                output_model=build_workout_schema([entry.key for entry in catalog]),
            )
        except Exception as exc:
            if is_insufficient_quota(exc):
                self.guard.record_credit_exhausted(log)
                self.guard.ensure_enabled()  # raises AIDisabled with the cooldown as Retry-After
                raise AIDisabled() from None
            error_code = self._provider_error_code(exc)
            self.guard.settle(log, status=AIUsageStatus.PROVIDER_ERROR, error_code=error_code)
            if isinstance(exc, openai.OpenAIError):
                # The SDK's message may echo the request: log only the error kind.
                logger.warning("AI provider error: %s", error_code)
            else:
                logger.exception("Unexpected error during the AI call (%s)", error_code)
            raise AIProviderError() from None

    @staticmethod
    def _provider_error_code(exc: Exception) -> str:
        if isinstance(exc, openai.APITimeoutError):
            return "TIMEOUT"
        if isinstance(exc, openai.APIConnectionError):
            return "CONNECTION_ERROR"
        if isinstance(exc, openai.RateLimitError):
            return "RATE_LIMITED"
        if isinstance(exc, openai.APIStatusError):
            return f"HTTP_{exc.status_code}"
        return f"UNEXPECTED_{type(exc).__name__}"[:64]

    # ----------------- VALIDATION (spec 4.2, 4.3) -----------------

    def _build_program(
        self, request: WorkoutRequest, workout: AIWorkout, catalog: list[CatalogEntry]
    ) -> Program:
        by_key = {entry.key: entry for entry in catalog}
        used_keys = [item.exercise_id for s in workout.sessions for q in s.sequences for item in q.items]
        progression_keys = [p.exercise_id for p in workout.progression]

        # 1. Every key belongs to this request's catalog.
        if any(key not in by_key for key in used_keys + progression_keys):
            raise _InvalidOutput(UNKNOWN_EXERCISE_ID)

        # 2. Every exercise still exists; slug, zone and resolution come from the DB.
        ids = {by_key[key].exercise_id for key in used_keys}
        exercises = {
            row["id"]: row
            for row in Exercise.objects.filter(id__in=ids).values(
                "id", "slug", "resolution", "practice_zone"
            )
        }
        if len(exercises) != len(ids):
            raise _InvalidOutput(EXERCISE_NOT_FOUND)

        def exercise(key: str) -> dict:
            return exercises[by_key[key].exercise_id]

        # 3. Shape, counts, lengths and values.
        self._check_shape(request, workout, used_keys, progression_keys)
        increments = {p.exercise_id: p.increment for p in workout.progression}
        for session in workout.sessions:
            for sequence in session.sequences:
                for item in sequence.items:
                    low, high = VALUE_BOUNDS.get(exercise(item.exercise_id)["resolution"], (1, 300))
                    last = item.value + (request.cycles - 1) * increments.get(item.exercise_id, 0)
                    if not (low <= item.value <= high and low <= last <= high):
                        raise _InvalidOutput(OUT_OF_BOUNDS)

        content = {
            "version": CONTENT_VERSION,
            "sessions": [
                {
                    "session": index + 1,
                    "focus": request.goal,
                    "sequences": [
                        [
                            {
                                "exercise": exercise(item.exercise_id)["slug"],
                                "value": item.value,
                                "practice_zone": exercise(item.exercise_id)["practice_zone"],
                            }
                            for item in sequence.items
                        ]
                        for sequence in session.sequences
                    ],
                }
                for index, session in enumerate(workout.sessions)
            ],
            "repeat": {
                "cycles": request.cycles,
                "progression": {
                    exercise(p.exercise_id)["slug"]: {"increment": p.increment, "per_cycle": 1}
                    for p in workout.progression
                },
            },
        }

        program = Program(
            owner=self.user,
            source=ProgramSource.AI,
            is_public=False,
            focus=request.goal,
            level=request.level,
            focus_axes=list(dict.fromkeys(workout.focus_axes)),
            content=content,
            slug=new_ai_slug(),
        )
        program.set_current_language(self.language)
        program.name = workout.name.strip()
        program.description = workout.description.strip()
        program.realistic_if = [c.strip() for c in workout.realistic_if]
        program.not_realistic_if = [c.strip() for c in workout.not_realistic_if]

        # 4. The same validator Program.save() runs (schema, slugs, climbing grouping,
        #    duration_days), on the unsaved program.
        try:
            ProgramDataValidator(program).validate_and_prepare()
        except DjangoValidationError:
            raise _InvalidOutput(CONTENT_INVALID) from None
        return program

    @staticmethod
    def _check_shape(request, workout, used_keys, progression_keys) -> None:
        sessions = workout.sessions
        if len(sessions) != request.sessions_per_cycle:
            raise _InvalidOutput(OUT_OF_BOUNDS)
        for session in sessions:
            if not 1 <= len(session.sequences) <= MAX_SEQUENCES_PER_SESSION:
                raise _InvalidOutput(OUT_OF_BOUNDS)
            if any(not 1 <= len(q.items) <= MAX_ITEMS_PER_SEQUENCE for q in session.sequences):
                raise _InvalidOutput(OUT_OF_BOUNDS)

        if len(workout.progression) > MAX_PROGRESSIONS:
            raise _InvalidOutput(OUT_OF_BOUNDS)
        if len(set(progression_keys)) != len(progression_keys) or not set(progression_keys) <= set(used_keys):
            raise _InvalidOutput(OUT_OF_BOUNDS)
        if any(not INCREMENT_BOUNDS[0] <= p.increment <= INCREMENT_BOUNDS[1] for p in workout.progression):
            raise _InvalidOutput(OUT_OF_BOUNDS)

        if not FOCUS_AXES_BOUNDS[0] <= len(set(workout.focus_axes)) <= FOCUS_AXES_BOUNDS[1]:
            raise _InvalidOutput(OUT_OF_BOUNDS)
        if not 0 < len(workout.name.strip()) <= NAME_MAX_LENGTH:
            raise _InvalidOutput(OUT_OF_BOUNDS)
        if len(workout.description.strip()) > DESCRIPTION_MAX_LENGTH:
            raise _InvalidOutput(OUT_OF_BOUNDS)
        for conditions in (workout.realistic_if, workout.not_realistic_if):
            if len(conditions) > CONDITIONS_MAX_ITEMS or any(
                not 0 < len(c.strip()) <= CONDITION_MAX_LENGTH for c in conditions
            ):
                raise _InvalidOutput(OUT_OF_BOUNDS)


# ─────────────────────────────────────────────────────────────────────────────
# Drafts (spec sections 3 and 6): generate-program/ stores, save-program/ persists
# ─────────────────────────────────────────────────────────────────────────────
TRANSLATED_FIELDS = ("name", "description", "realistic_if", "not_realistic_if")


def new_ai_slug() -> str:
    return f"{AI_SLUG_PREFIX}{uuid.uuid4().hex[:12]}"


def create_draft(user, request: WorkoutRequest, generated: GeneratedWorkout, language: str) -> AIProgramDraft:
    program = generated.program
    return AIProgramDraft.objects.create(
        user=user,
        usage_log=generated.usage_log,
        language=language,
        request_params=asdict(request),
        payload={
            "name": program.name,
            "description": program.description,
            "realistic_if": program.realistic_if,
            "not_realistic_if": program.not_realistic_if,
            "focus": program.focus,
            "level": program.level,
            "focus_axes": program.focus_axes,
            "content": program.content,
        },
        expires_at=timezone.now() + timedelta(hours=settings.AI_DRAFT_TTL_HOURS),
    )


@transaction.atomic
def save_draft(user, draft_id, name: str | None = None) -> Program:
    """
    Persist a draft as a private Program of `user` (owner, source=ai).

    Another user's draft is 404, like an unknown one, so its existence does not leak.
    Texts are written in the generation language and copied to "en" when different,
    so parler's "en" fallback always resolves. Program.save() re-runs ProgramDataValidator.
    """
    try:
        draft = AIProgramDraft.objects.select_for_update().get(pk=draft_id, user=user)
    except AIProgramDraft.DoesNotExist:
        raise NotFound() from None
    if draft.saved_program_id:
        raise DraftAlreadySaved(draft.saved_program_id)
    if draft.expires_at <= timezone.now():
        raise DraftExpired()

    payload = draft.payload
    texts = {field: payload[field] for field in TRANSLATED_FIELDS}
    if name and name.strip():
        texts["name"] = name.strip()

    program = Program(
        owner=user,
        source=ProgramSource.AI,
        is_public=False,
        focus=payload["focus"],
        level=payload["level"],
        focus_axes=payload["focus_axes"],
        content=payload["content"],
        slug=new_ai_slug(),
    )
    for language in dict.fromkeys([draft.language, "en"]):
        program.set_current_language(language)
        for field, value in texts.items():
            setattr(program, field, value)
    program.set_current_language(draft.language)
    program.save()

    draft.saved_program = program
    draft.save(update_fields=["saved_program", "updated_at"])
    return program

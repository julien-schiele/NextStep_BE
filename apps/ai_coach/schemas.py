"""
Structured output of the AI Coach (docs/v2-ai-coach-spec.md, section 4.3).

The model fills `AIWorkout`; it never writes `Program.content` itself. Exercise ids are
short per-request catalog keys (`E01`…`E25`, spec 4.2): `build_workout_schema(keys)`
narrows `exercise_id` to a `Literal` of this request's keys, so OpenAI's strict decoding
cannot emit an id outside the catalog.

The JSON schema sent to OpenAI only carries types and enums: every model is
`extra="forbid"` with all fields required (what strict mode demands). Lengths, counts
and value bounds are checked server-side after parsing (`WorkoutGeneratorService`),
so the schema never depends on which JSON Schema keywords strict mode accepts.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, create_model

from apps.programs.schemas import FocusAxisLiteral

CATALOG_KEY_PREFIX = "E"


def catalog_key(index: int) -> str:
    """0 → "E01", 24 → "E25"."""
    return f"{CATALOG_KEY_PREFIX}{index + 1:02d}"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AIItem(StrictModel):
    exercise_id: str
    value: int


class AISequence(StrictModel):
    items: list[AIItem]


class AISession(StrictModel):
    sequences: list[AISequence]


class AIProgression(StrictModel):
    exercise_id: str
    increment: int


class AIWorkout(StrictModel):
    name: str
    description: str
    focus_axes: list[FocusAxisLiteral]
    sessions: list[AISession]
    progression: list[AIProgression]
    realistic_if: list[str]
    not_realistic_if: list[str]


def build_workout_schema(keys: list[str]) -> type[AIWorkout]:
    """
    Subclasses of the models above whose `exercise_id` only accepts `keys`.

    The result is still an `AIWorkout`, so the service handles both the same way.
    """
    if not keys:
        raise ValueError("The catalog must hold at least one exercise.")
    key_type = Literal[tuple(keys)]

    item = create_model("AIItem", __base__=AIItem, exercise_id=(key_type, ...))
    sequence = create_model("AISequence", __base__=AISequence, items=(list[item], ...))
    session = create_model("AISession", __base__=AISession, sequences=(list[sequence], ...))
    progression = create_model("AIProgression", __base__=AIProgression, exercise_id=(key_type, ...))
    return create_model(
        "AIWorkout",
        __base__=AIWorkout,
        sessions=(list[session], ...),
        progression=(list[progression], ...),
    )

"""Serializers of the AI Coach API (docs/v2-ai-coach-spec.md, section 6)."""

from rest_framework import serializers

from apps.programs.choices import Focus, Level
from apps.programs.serializers import ProgramDetailSerializer

from .choices import AIBlockingReason
from .prompt import NOTES_MAX_LENGTH
from .services import CYCLES_BOUNDS, SESSIONS_PER_CYCLE_BOUNDS


# ----------------- quota/ -----------------
class AIQuotaSerializer(serializers.Serializer):
    tokens_used = serializers.IntegerField()
    tokens_limit = serializers.IntegerField()
    generations_used = serializers.IntegerField()
    generations_limit = serializers.IntegerField()
    can_generate = serializers.BooleanField()
    blocking_reason = serializers.ChoiceField(choices=AIBlockingReason.choices, allow_null=True)
    resets_at = serializers.DateTimeField(allow_null=True)

    @staticmethod
    def from_status(status) -> dict:
        return {
            "tokens_used": status.usage.tokens_used,
            "tokens_limit": status.tokens_limit,
            "generations_used": status.usage.generations_used,
            "generations_limit": status.generations_limit,
            "can_generate": status.can_generate,
            "blocking_reason": status.blocking_reason,
            "resets_at": status.usage.resets_at,
        }


# ----------------- generate-program/ -----------------
class GenerateProgramRequestSerializer(serializers.Serializer):
    goal = serializers.ChoiceField(choices=Focus.choices)
    level = serializers.ChoiceField(choices=Level.choices)
    sessions_per_cycle = serializers.IntegerField(
        min_value=SESSIONS_PER_CYCLE_BOUNDS[0], max_value=SESSIONS_PER_CYCLE_BOUNDS[1]
    )
    cycles = serializers.IntegerField(min_value=CYCLES_BOUNDS[0], max_value=CYCLES_BOUNDS[1])
    notes = serializers.CharField(
        max_length=NOTES_MAX_LENGTH, required=False, allow_blank=True, default=""
    )


class AIProgramPreviewSerializer(ProgramDetailSerializer):
    """
    The unsaved generated program, in the same shape as GET /api/programs/{id}/ (content
    expanded by ProgramService.compute_preview), so the frontend reuses its components.
    """

    class Meta(ProgramDetailSerializer.Meta):
        fields = [
            "name",
            "description",
            "realistic_if",
            "not_realistic_if",
            "focus",
            "level",
            "duration_days",
            "focus_axes",
            "content",
        ]
        read_only_fields = fields


class AIUsageSerializer(serializers.Serializer):
    """Tokens of this generation (real usage reported by OpenAI)."""

    prompt_tokens = serializers.IntegerField()
    completion_tokens = serializers.IntegerField()
    total_tokens = serializers.IntegerField()


class GenerateProgramResponseSerializer(serializers.Serializer):
    draft_id = serializers.UUIDField()
    expires_at = serializers.DateTimeField()
    program = AIProgramPreviewSerializer()
    usage = AIUsageSerializer()
    quota = AIQuotaSerializer()


# ----------------- save-program/ -----------------
class SaveProgramRequestSerializer(serializers.Serializer):
    draft_id = serializers.UUIDField()
    name = serializers.CharField(max_length=200, required=False, allow_blank=True)


class SaveProgramResponseSerializer(serializers.Serializer):
    program_id = serializers.UUIDField()


# ----------------- errors -----------------
class AIErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    detail = serializers.CharField()
    program_id = serializers.UUIDField(required=False, help_text="Only with DRAFT_ALREADY_SAVED")

"""
AI Coach API (docs/v2-ai-coach-spec.md, sections 2 and 6), mounted at /api/ai/.

Access: the project's default JWT authentication and `permissions.IsAuthenticated`, the
class ProgramViewSet uses for reading programs. DRF order: authentication → permission
(401) → throttles (generate-program only, 429 THROTTLED) → handler.

Errors: `{"code": "<CODE>", "detail": "<translated message>"}`; DRF sets Retry-After
from the exception's `wait`.
"""

from django.utils import translation
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, status
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import APIView

from .serializers import (
    AIErrorSerializer,
    AIProgramPreviewSerializer,
    AIQuotaSerializer,
    GenerateProgramRequestSerializer,
    GenerateProgramResponseSerializer,
    SaveProgramRequestSerializer,
    SaveProgramResponseSerializer,
)
from .services import WorkoutGeneratorService, WorkoutRequest, create_draft, save_draft
from .throttles import AIGenerationThrottleMixin
from .token_budget import TokenBudgetGuard


class AIErrorEnvelopeMixin:
    """Adds the stable `code` (and any `extra` fields) next to DRF's translated `detail`."""

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        data = response.data
        if isinstance(exc, APIException) and isinstance(data, dict) and "detail" in data:
            codes = exc.get_codes()
            if isinstance(codes, str):
                data["code"] = codes
            data.update(getattr(exc, "extra", {}))
        return response


def quota_payload(user) -> dict:
    return AIQuotaSerializer.from_status(TokenBudgetGuard(user).quota_status())


class AIQuotaView(AIErrorEnvelopeMixin, APIView):
    """Current user's rolling-24h usage. Not throttled, writes nothing, no model call."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses={200: AIQuotaSerializer, 401: AIErrorSerializer})
    def get(self, request):
        return Response(AIQuotaSerializer(quota_payload(request.user)).data)


class GenerateProgramView(AIErrorEnvelopeMixin, AIGenerationThrottleMixin, APIView):
    """Generate a workout and keep it as a draft; nothing is added to the user's programs."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=GenerateProgramRequestSerializer,
        responses={
            200: GenerateProgramResponseSerializer,
            **{code: AIErrorSerializer for code in (400, 401, 422, 429, 502, 503)},
        },
    )
    def post(self, request):
        serializer = GenerateProgramRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        workout_request = WorkoutRequest(**serializer.validated_data)
        language = (translation.get_language() or "en").split("-")[0]

        generated = WorkoutGeneratorService(request.user, language=language).generate(workout_request)
        draft = create_draft(request.user, workout_request, generated, language)

        return Response(
            {
                "draft_id": draft.id,
                "expires_at": draft.expires_at,
                "program": AIProgramPreviewSerializer(generated.program).data,
                "usage": {
                    "prompt_tokens": generated.usage_log.prompt_tokens,
                    "completion_tokens": generated.usage_log.completion_tokens,
                    "total_tokens": generated.usage_log.total_tokens,
                },
                "quota": quota_payload(request.user),
            }
        )


class SaveProgramView(AIErrorEnvelopeMixin, APIView):
    """Persist one of the user's drafts as a private program. Idempotent, not throttled."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=SaveProgramRequestSerializer,
        responses={
            201: SaveProgramResponseSerializer,
            **{code: AIErrorSerializer for code in (400, 401, 404, 409, 410)},
        },
    )
    def post(self, request):
        serializer = SaveProgramRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        program = save_draft(
            request.user,
            serializer.validated_data["draft_id"],
            name=serializer.validated_data.get("name"),
        )
        return Response({"program_id": program.id}, status=status.HTTP_201_CREATED)

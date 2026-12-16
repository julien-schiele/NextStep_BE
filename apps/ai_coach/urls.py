# Mounted at /api/ai/ in core/urls.py (docs/v2-ai-coach-spec.md, section 6).
from django.urls import path

from .views import AIQuotaView, GenerateProgramView, SaveProgramView

urlpatterns = [
    path("quota/", AIQuotaView.as_view(), name="ai-quota"),
    path("generate-program/", GenerateProgramView.as_view(), name="ai-generate-program"),
    path("save-program/", SaveProgramView.as_view(), name="ai-save-program"),
]

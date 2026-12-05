"""Assistant service: models routes (1 operation under /models)."""

from typing import Any

from fastapi import APIRouter, Depends

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.llm.models import (
    AUTO_ID,
    ChatModel,
    available_chat_models,
    workspace_ai_available,
)


def _model_payload(model: ChatModel, *, unlocked: bool = False) -> dict[str, Any]:
    return {
        "id": model.id,
        "provider": model.provider,
        "label": model.label,
        "tagline": model.tagline,
        "tagline_de": model.tagline_de,
        "impact": model.cost_tier,
        "cost_tier": model.cost_tier,
        "reasoning": model.reasoning_visible,
        "default": model.id == AUTO_ID,
        "locked": bool(model.locked and (not unlocked)),
    }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the models routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/models")
    def chat_models(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """Return the deployment-configured model catalog."""
        del ctx
        return {
            "scope": "community",
            "default_id": AUTO_ID,
            "routing_mode": "configured",
            "content_scope": "deployment_controlled",
            "runtime_capabilities": {
                "web_search": get_settings().websearch_enabled,
                "pubmed": get_settings().pubmed_ready,
            },
            "ai_available": workspace_ai_available(),
            "models": [_model_payload(model, unlocked=True) for model in available_chat_models()],
        }

    return router

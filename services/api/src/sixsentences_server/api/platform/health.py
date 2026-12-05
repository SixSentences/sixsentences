"""Platform service: health routes (2 operations under /health)."""

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from sixsentences_server.api.context import AppContext
from sixsentences_server.ops.health import collect_operator_health


def _operator_health_payload() -> dict[str, Any]:
    """Collect detailed runtime signals for authenticated operators."""
    return collect_operator_health()


def build_router(ctx: AppContext) -> APIRouter:
    """Register the health routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/health")
    def health() -> dict[str, str]:
        """Public liveness exposes one aggregate state and no internals."""
        return {"status": str(_operator_health_payload()["status"])}

    @router.get("/health/ready")
    def readiness() -> Response:
        """Return only the aggregate readiness state to unauthenticated callers."""
        runtime = _operator_health_payload()
        # An optional literature corpus must not block the rest of the workspace.
        # Its search paths retain their own CorpusNotSyncedError guard.
        ready = runtime["status"] == "ok"
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ready" if ready else "not_ready"},
        )

    return router

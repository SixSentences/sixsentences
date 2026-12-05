"""Platform service: usage routes (1 operation under /usage)."""

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, model_validator

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.entitlements import (
    _require_pubmed_runtime,
    _require_web_search_runtime,
)
from sixsentences_server.api.shared.models import _resolve_chat_model_for
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import Org, db_session
from sixsentences_server.core.entitlements import (
    agent_tool_cost,
    capacity_budget_for_org,
    plan_for_org,
    question_cost,
    search_capacity_estimate,
)


class UsageEstimateRequest(BaseModel):
    mode: str = Field(default="search", pattern="^(search|ask)$")
    model: str = Field(default="auto", max_length=60)
    input_chars: int = Field(default=0, ge=0, le=100000)
    screen: bool = False
    live: bool = False
    pubmed: bool = False
    snowball: bool = False
    semantic: bool = False
    acquire: bool = False
    full_text: bool = False
    web_search: bool = False
    exhaustive: bool = False
    document_count: int = Field(default=0, ge=0, le=20)
    import_count: int = Field(default=0, ge=0, le=10)
    paper_limit: int = Field(default=0, ge=0, le=100000)
    screen_limit: int = Field(default=0, ge=0, le=100000)
    retrieval_limit: int = Field(default=100000, ge=1, le=100000)

    @model_validator(mode="after")
    def validate_mode_features(self) -> "UsageEstimateRequest":
        """Keep estimates aligned with features the selected mode can run."""

        if self.mode == "ask" and self.pubmed:
            raise ValueError("pubmed is only available for search runs")
        return self


def build_router(ctx: AppContext) -> APIRouter:
    """Register the usage routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/usage/estimate")
    def estimate_usage(
        body: UsageEstimateRequest, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """A pre-flight percentage, never a fixed public per-click price."""
        _require_web_search_runtime(body.web_search)
        _require_pubmed_runtime(body.pubmed)
        with db_session() as session:
            org = session.get(Org, ctx.org_id)
            assert org is not None
            plan = plan_for_org(org)
            model = _resolve_chat_model_for(session, ctx, body.model)
            base_units = (
                question_cost(model.multiplier, plan=plan, input_chars=body.input_chars)
                if body.mode == "ask"
                else 0
            )
            expected_screening = 0
            reserved_units = search_capacity_estimate(session, org) if body.mode == "search" else 0
            adaptive_agent_units = (
                agent_tool_cost(6, model.multiplier, plan=plan) if body.mode == "ask" else 0
            )
            units = base_units + adaptive_agent_units + reserved_units
            capacity_budget = capacity_budget_for_org(org, plan)
            percent = round(units / capacity_budget * 100, 1) if capacity_budget else None
            relative = percent or 0
            level = (
                "light"
                if relative < 2
                else "focused"
                if relative < 6
                else "deep"
                if relative < 14
                else "extensive"
            )
            factors: list[str] = []
            labels = [
                (body.screen, "AI screening"),
                (body.live, "live discovery"),
                (body.pubmed, "PubMed discovery"),
                (body.snowball, "citation snowballing"),
                (body.semantic, "semantic sweep"),
                (body.acquire or body.full_text, "full-text work"),
                (body.web_search, "web sources"),
                (body.document_count > 0, "attached documents"),
            ]
            factors.extend((label for active, label in labels if active))
            if body.mode == "ask":
                factors.append("adaptive agent depth")
            return {
                "level": "flexible" if capacity_budget is None else level,
                "percent": percent,
                "percent_low": round(base_units / capacity_budget * 100, 1)
                if capacity_budget
                else None,
                "percent_high": percent,
                "records_reserved": expected_screening,
                "factors": factors[:4],
                "note": "The range starts with a direct answer and grows with actual agent steps, sources read and answer depth."
                if body.mode == "ask"
                else "This is the maximum temporary allocation, not a fixed fee. Only actual AI processing uses capacity; unused allocation is released when the search finishes or is cancelled.",
            }

    return router

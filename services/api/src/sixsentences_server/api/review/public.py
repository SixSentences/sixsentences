"""Review service: public routes (2 operations under /public)."""

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.http import _throttle
from sixsentences_server.api.shared.runs import _final_decisions, _public_review_reason
from sixsentences_server.config import get_settings
from sixsentences_server.connectors.retractions import load_retracted_dois
from sixsentences_server.core.db import ProtocolRow, Run, RunShareRow, db_session
from sixsentences_server.core.models import PrismaCounts, ReviewProtocol
from sixsentences_server.ranking.scorer import rank_works
from sixsentences_server.reporting.exports import works_for_run
from sixsentences_server.reporting.methods import render_methods
from sixsentences_server.reporting.prisma import render_flow_svg


def _shared_run(session: Session, token: str) -> Run:
    share = session.scalar(select(RunShareRow).where(RunShareRow.token == token))
    run = session.get(Run, share.run_id) if share is not None else None
    if run is None or run.status != "completed":
        raise HTTPException(404, "this share link is not active")
    return run


def build_router(ctx: AppContext) -> APIRouter:
    """Register the public routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)
    _public_read_limiter = ctx.public_read_limiter

    @router.get("/public/runs/{token}")
    def public_shared_run(token: str, request: Request) -> dict[str, Any]:
        """The shared record: frozen protocol, counts, methods and every
        include/exclude decision with its reason. No workspace internals."""
        _throttle(_public_read_limiter, request)
        with db_session() as session:
            run = _shared_run(session, token)
            protocol: ReviewProtocol | None = None
            if run.protocol_id is not None:
                protocol_row = session.get(ProtocolRow, run.protocol_id)
                if protocol_row is not None:
                    protocol = ReviewProtocol.model_validate(protocol_row.payload)
            works = works_for_run(session, run.id, org_id=run.org_id)
            ranking_protocol = protocol or ReviewProtocol(
                question=run.question, query_string=run.question
            )
            retracted_dois = load_retracted_dois(get_settings().data_dir)
            retracted_ids = frozenset(
                work.id for work in works if (work.doi or "").lower() in retracted_dois
            )
            ranked = rank_works(works, ranking_protocol, retracted_ids=retracted_ids)
            final = _final_decisions(session, run.id, run.org_id)
            items: list[dict[str, Any]] = []
            for position, rw in enumerate(ranked, start=1):
                decision = final.get(rw.work.id)
                items.append(
                    {
                        "rank": position,
                        "id": rw.work.id,
                        "title": rw.work.title,
                        "authors": rw.work.authors,
                        "year": rw.work.year,
                        "venue": rw.work.venue,
                        "doi": rw.work.doi,
                        "oa_url": rw.work.oa_url,
                        "cited_by_count": rw.work.cited_by_count,
                        "score": rw.score,
                        "retracted": rw.retracted,
                        "verdict": decision.verdict if decision else None,
                        "verdict_reason": _public_review_reason(decision.reason)
                        if decision
                        else None,
                    }
                )
            return {
                "title": run.title or run.question,
                "question": run.question,
                "created_at": run.created_at.isoformat(),
                "query_string": protocol.query_string if protocol else "",
                "inclusion_criteria": protocol.inclusion_criteria if protocol else [],
                "exclusion_criteria": protocol.exclusion_criteria if protocol else [],
                "prisma": dict(run.prisma or {}),
                "methods": render_methods(session, run),
                "works": items,
            }

    @router.get("/public/runs/{token}/prisma.svg")
    def public_shared_run_prisma(token: str, request: Request) -> Response:
        _throttle(_public_read_limiter, request)
        with db_session() as session:
            run = _shared_run(session, token)
            if not run.prisma:
                raise HTTPException(404, "the run has no PRISMA data")
            svg = render_flow_svg(PrismaCounts(**run.prisma))
        return Response(content=svg, media_type="image/svg+xml")

    return router

"""Assistant service: mcp routes (1 operation under /mcp)."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.entitlements import _http_402
from sixsentences_server.api.shared.runs import _final_decisions, _owned_run, _public_review_reason
from sixsentences_server.config import get_settings
from sixsentences_server.connectors.retractions import load_retracted_dois
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import Org, ProtocolRow, Run, db_session
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.core.entitlements import EntitlementError, check_capability
from sixsentences_server.core.models import ReviewProtocol
from sixsentences_server.core.plans import Capability
from sixsentences_server.corpus.duckdb_store import CorpusNotSyncedError, DuckDBCorpus
from sixsentences_server.mcp.server import (
    McpToolError,
    handle_rpc,
    invalid_query_text,
    unknown_tool_text,
)
from sixsentences_server.querylang.parser import QueryParseError, parse_query
from sixsentences_server.ranking.scorer import rank_works
from sixsentences_server.reporting.exports import render, works_for_run
from sixsentences_server.reporting.methods import render_methods


def _call_mcp_tool(session: Session, ctx: AuthContext, name: str, arguments: dict[str, Any]) -> Any:
    if name == "list_runs":
        rows = [
            row
            for row in session.scalars(
                select(Run)
                .where(Run.org_id == ctx.org_id, Run.status == "completed")
                .order_by(Run.created_at.desc())
                .limit(200)
            ).all()
            if _run_visible_to_user(row, ctx.user_id)
        ][:50]
        return {
            "runs": [
                {
                    "run_id": row.public_id,
                    "title": row.title or row.question,
                    "question": row.question,
                    "created_at": row.created_at.isoformat(),
                    "prisma": dict(row.prisma or {}),
                }
                for row in rows
            ]
        }
    if name == "search_literature":
        query_text = str(arguments.get("query") or "").strip()
        limit = max(1, min(int(arguments.get("limit") or 10), 25))
        try:
            ast = parse_query(query_text)
        except QueryParseError as exc:
            raise McpToolError(invalid_query_text(query_text)) from exc
        corpus = DuckDBCorpus(get_settings().corpus_dir)
        try:
            works = corpus.search(ast, limit=200)
        except CorpusNotSyncedError as exc:
            raise McpToolError("the literature corpus is not synced on this workspace") from exc
        ranked = rank_works(works, ReviewProtocol(question=query_text, query_string=query_text))
        return {
            "query": query_text,
            "works": [
                {
                    "id": rw.work.id,
                    "title": rw.work.title,
                    "authors": rw.work.authors,
                    "year": rw.work.year,
                    "venue": rw.work.venue,
                    "doi": rw.work.doi,
                    "cited_by_count": rw.work.cited_by_count,
                    "score": rw.score,
                    "explanation": rw.explanation,
                }
                for rw in ranked[:limit]
            ],
        }
    if name == "get_run_record":
        run = _owned_run(session, str(arguments.get("run_id") or ""), ctx)
        if run.status != "completed":
            raise McpToolError("the run is not completed yet")
        limit = max(1, min(int(arguments.get("limit") or 50), 200))
        protocol: ReviewProtocol | None = None
        if run.protocol_id is not None:
            protocol_row = session.get(ProtocolRow, run.protocol_id)
            if protocol_row is not None:
                protocol = ReviewProtocol.model_validate(protocol_row.payload)
        works = works_for_run(session, run.id, org_id=ctx.org_id)
        ranking_protocol = protocol or ReviewProtocol(
            question=run.question, query_string=run.question
        )
        retracted_dois = load_retracted_dois(get_settings().data_dir)
        retracted_ids = frozenset(
            work.id for work in works if (work.doi or "").lower() in retracted_dois
        )
        ranked = rank_works(works, ranking_protocol, retracted_ids=retracted_ids)
        final = _final_decisions(session, run.id, ctx.org_id)
        items: list[dict[str, Any]] = []
        for position, rw in enumerate(ranked[:limit], start=1):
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
                    "cited_by_count": rw.work.cited_by_count,
                    "score": rw.score,
                    "retracted": rw.retracted,
                    "verdict": decision.verdict if decision else None,
                    "verdict_reason": _public_review_reason(decision.reason) if decision else None,
                }
            )
        return {
            "title": run.title or run.question,
            "question": run.question,
            "query_string": protocol.query_string if protocol else "",
            "inclusion_criteria": protocol.inclusion_criteria if protocol else [],
            "exclusion_criteria": protocol.exclusion_criteria if protocol else [],
            "prisma": dict(run.prisma or {}),
            "methods": render_methods(session, run),
            "works": items,
        }
    if name == "get_bibliography":
        run = _owned_run(session, str(arguments.get("run_id") or ""), ctx)
        if run.status != "completed":
            raise McpToolError("the run is not completed yet")
        fmt = str(arguments.get("format") or "bibtex")
        if fmt not in {"bibtex", "ris"}:
            raise McpToolError("format must be bibtex or ris")
        works = works_for_run(session, run.id, included_only=True, org_id=ctx.org_id)
        if not works:
            raise McpToolError("the run has no included works yet")
        return render(works, fmt)
    raise McpToolError(unknown_tool_text(name))


def build_router(ctx: AppContext) -> APIRouter:
    """Register the mcp routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/mcp")
    async def mcp_endpoint(request: Request, ctx: AuthContext = Depends(require_auth)) -> Response:
        """Model Context Protocol over Streamable HTTP (JSON-RPC 2.0): the
        workspace's verified literature tools for external agents, behind the
        same plan gate as the other automation surfaces."""
        with db_session() as session:
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_capability(org, Capability.AUTOMATION)
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            payload = await request.json()
            status, body = handle_rpc(
                payload, lambda name, args: _call_mcp_tool(session, ctx, name, args)
            )
        if body is None:
            return Response(status_code=status)
        return JSONResponse(body, status_code=status)

    return router

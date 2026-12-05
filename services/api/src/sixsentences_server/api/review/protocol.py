"""Review service: protocol routes (10 operations under /runs)."""

import json
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.helpers import (
    _DOCX_MEDIA,
    _protocol_web_search_scope_sha256,
    _public_protocol_payload,
    _resume_config_without_unconfirmed_web_search,
)
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.entitlements import (
    _http_402,
    _require_public_web_search_scope,
    _require_pubmed_runtime,
    _require_web_search_runtime,
)
from sixsentences_server.api.shared.models import _build_pool, _scoped_action_pool
from sixsentences_server.api.shared.runs import _owned_run
from sixsentences_server.config import get_settings
from sixsentences_server.core import control
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import ExtractionRow, Org, ProtocolRow, RunEvent, db_session
from sixsentences_server.core.entitlements import EntitlementError, plan_for_org, question_cost
from sixsentences_server.core.models import PrismaCounts, ReviewProtocol, RunStatus, SearchExecution
from sixsentences_server.core.protocol import synthesize_protocol
from sixsentences_server.core.state import set_status
from sixsentences_server.jobs import enqueue_job
from sixsentences_server.querylang.parser import QueryParseError, parse_query
from sixsentences_server.querylang.translate import translations
from sixsentences_server.reporting.compliance import (
    build_checklist,
    render_checklist_markdown,
    render_preregistration,
)
from sixsentences_server.reporting.methods import render_methods
from sixsentences_server.reporting.prisma import render_flow_svg, render_search_appendix
from sixsentences_server.reporting.styles import build_docx


class ProtocolApprove(BaseModel):
    inclusion_criteria: list[str] | None = Field(default=None, max_length=50)
    exclusion_criteria: list[str] | None = Field(default=None, max_length=50)
    query_string: str | None = Field(default=None, max_length=4000)
    web_search_public_data_confirmed: bool = False


def build_router(ctx: AppContext) -> APIRouter:
    """Register the protocol routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/runs/{run_id}/methods")
    def get_run_methods(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            return {"methods": render_methods(session, run)}

    @router.get("/runs/{run_id}/prisma-checklist")
    def prisma_checklist(
        run_id: str, format: str = "json", ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        """The PRISMA 2020 checklist, pre-filled with what this run's
        artifacts already carry versus what only the author can write."""
        if format not in ("json", "md", "docx"):
            raise HTTPException(400, "format must be json, md or docx")
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            has_extraction = (
                session.scalar(
                    select(func.count(ExtractionRow.id)).where(
                        ExtractionRow.run_id == run.id, ExtractionRow.status == "done"
                    )
                )
                or 0
            ) > 0
            prisma = PrismaCounts(**run.prisma) if run.prisma else None
        rows = build_checklist(prisma, has_extraction)
        if format == "json":
            return Response(content=json.dumps({"items": rows}), media_type="application/json")
        markdown = render_checklist_markdown(rows)
        if format == "md":
            return Response(content=markdown, media_type="text/markdown; charset=utf-8")
        payload = build_docx(
            [
                {"kind": "heading", "text": "PRISMA 2020 checklist"},
                {
                    "kind": "table",
                    "headers": ["Item", "Requirement", "Status", "Note"],
                    "rows": [[r["item"], r["label"], r["status"], r["note"]] for r in rows],
                },
            ]
        )
        return Response(
            content=payload,
            media_type=_DOCX_MEDIA,
            headers={"Content-Disposition": 'attachment; filename="prisma-checklist.docx"'},
        )

    @router.get("/runs/{run_id}/search-appendix")
    def search_appendix(run_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        """PRISMA-S: every executed search, verbatim, as supplement text."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            event = session.scalar(
                select(RunEvent)
                .where(RunEvent.run_id == run.id, RunEvent.event == "search_executions")
                .order_by(RunEvent.id.desc())
            )
            if event is None:
                raise HTTPException(
                    409,
                    "this run predates search-appendix capture; re-run the search to record it",
                )
            executions = [
                SearchExecution(**item) for item in (event.payload or {}).get("executions", [])
            ]
        return Response(
            content=render_search_appendix(executions),
            media_type="text/plain; charset=utf-8",
        )

    @router.get("/runs/{run_id}/preregistration")
    def preregistration(
        run_id: str, format: str = "md", ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        """The frozen protocol as an OSF/PROSPERO-style preregistration."""
        if format not in ("md", "docx"):
            raise HTTPException(400, "format must be md or docx")
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if run.protocol_id is None:
                raise HTTPException(409, "the run has no protocol yet")
            proto_row = session.get(ProtocolRow, run.protocol_id)
            if proto_row is None:
                raise HTTPException(409, "the run has no protocol yet")
            protocol = ReviewProtocol.model_validate(proto_row.payload)
            markdown = render_preregistration(
                protocol, corpus_version=run.corpus_version, question=run.question
            )
        if format == "md":
            return Response(content=markdown, media_type="text/markdown; charset=utf-8")
        blocks: list[dict[str, Any]] = []
        for block in markdown.split("\n\n"):
            text = block.strip()
            if not text:
                continue
            if text.startswith("#"):
                blocks.append({"kind": "heading", "text": text.lstrip("# ")})
            else:
                blocks.append({"kind": "paragraph", "text": text})
        return Response(
            content=build_docx(blocks),
            media_type=_DOCX_MEDIA,
            headers={"Content-Disposition": 'attachment; filename="preregistration.docx"'},
        )

    @router.get("/runs/{run_id}/query-translations")
    def query_translations(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """The run's boolean query in PubMed, Scopus, Web of Science and IEEE
        Xplore syntax — run it there, export the results, upload the export
        under /imports and attach it to the next run."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if run.protocol_id is None:
                raise HTTPException(409, "the run has no protocol yet")
            proto_row = session.get(ProtocolRow, run.protocol_id)
            if proto_row is None:
                raise HTTPException(409, "the run has no protocol yet")
            protocol = ReviewProtocol.model_validate(proto_row.payload)
        try:
            ast = parse_query(protocol.query_string)
        except QueryParseError as exc:
            raise HTTPException(422, f"query cannot be parsed: {exc}") from exc
        return {
            "internal": protocol.query_string,
            "targets": translations(ast),
            "note": "Run the translated query in the target database, export RIS/BibTeX, and upload it under imports to close the loop.",
        }

    @router.get("/runs/{run_id}/prisma.svg")
    def prisma_diagram(run_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        """The run's PRISMA 2020 flow as a paper-ready SVG diagram."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if not run.prisma:
                raise HTTPException(404, "the run has no PRISMA data yet")
            svg = render_flow_svg(PrismaCounts(**run.prisma))
            filename = f"prisma-{run.public_id}.svg"
        return Response(
            content=svg,
            media_type="image/svg+xml",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/runs/{run_id}/protocol")
    def get_protocol(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if run.protocol_id is None:
                raise HTTPException(404, "protocol not synthesized yet")
            protocol = session.get(ProtocolRow, run.protocol_id)
            if protocol is None:
                raise HTTPException(404, "protocol not found")
            return {
                "run_status": run.status,
                "protocol": _public_protocol_payload(protocol.payload),
            }

    @router.post("/runs/{run_id}/protocol/approve", status_code=202)
    def approve_protocol(
        run_id: str,
        body: ProtocolApprove,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        from sixsentences_server.api.review.jobs import _resume

        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            locked_run = control.lock_run(session, run.id, org_id=ctx.org_id)
            if locked_run is None:
                raise HTTPException(404, "run not found")
            run = locked_run
            if run.status != "awaiting_protocol_approval":
                raise HTTPException(409, f"run is not awaiting approval (status={run.status})")
            row = session.get(ProtocolRow, run.protocol_id) if run.protocol_id else None
            if row is None:
                raise HTTPException(404, "protocol not found")
            protocol = ReviewProtocol.model_validate(row.payload)
            if body.inclusion_criteria is not None:
                protocol.inclusion_criteria = body.inclusion_criteria
            if body.exclusion_criteria is not None:
                protocol.exclusion_criteria = body.exclusion_criteria
            if body.query_string is not None:
                try:
                    parse_query(body.query_string)
                except QueryParseError as exc:
                    raise HTTPException(400, f"invalid query_string: {exc}") from exc
                protocol.query_string = body.query_string
            config = _resume_config_without_unconfirmed_web_search(session, run)
            _require_pubmed_runtime(bool(config.get("pubmed")))
            if config.get("web_search"):
                _require_web_search_runtime(True)
                _require_public_web_search_scope(True, body.web_search_public_data_confirmed)
                config = {
                    **config,
                    "web_search_public_data_confirmed": True,
                    "web_search_protocol_scope_sha256": _protocol_web_search_scope_sha256(
                        run.question, protocol
                    ),
                }
                run.config = config
            set_status(run, RunStatus.RUNNING)
            resolved_id = run.id
            # State transition and durable outbox row are committed together;
            # the row lock makes approval single-use under parallel requests.
            enqueue_job(
                background,
                _resume,
                resolved_id,
                protocol.model_dump(mode="json"),
                config,
                session=session,
                queue_org_id=ctx.org_id,
            )
        return {"id": resolved_id, "status": "running"}

    @router.post("/runs/{run_id}/protocol/regenerate")
    def regenerate_protocol(
        run_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Synthesize a fresh protocol draft while the run waits at the gate —
        for when the first draft misses the point. Each draft is persisted as a
        new version; the audit trail keeps them all."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if run.status != "awaiting_protocol_approval":
                raise HTTPException(409, f"run is not awaiting approval (status={run.status})")
            previous = session.get(ProtocolRow, run.protocol_id) if run.protocol_id else None
            org = session.get(Org, run.org_id)
            assert org is not None
            base_pool = _build_pool(get_settings())
            if base_pool is None:
                protocol = synthesize_protocol(run.question, None)
            else:
                units = question_cost(plan=plan_for_org(org))
                try:
                    with _scoped_action_pool(
                        session,
                        org,
                        action="protocol_regeneration",
                        resource_type="run",
                        resource_id=run.id,
                        run_id=run.id,
                        reserve_credits=units,
                    ) as pool:
                        protocol = synthesize_protocol(run.question, pool)
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
            row = ProtocolRow(
                org_id=run.org_id,
                project_id=run.project_id,
                version=previous.version + 1 if previous else 1,
                payload=protocol.model_dump(mode="json"),
            )
            session.add(row)
            session.flush()
            run.protocol_id = row.id
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run.id,
                    stage="protocol_synthesis",
                    event="protocol_regenerated",
                    payload={
                        "synthesized_by": protocol.synthesized_by,
                        "query": protocol.query_string,
                        "version": row.version,
                    },
                )
            )
            return {
                "run_status": run.status,
                "protocol": _public_protocol_payload(row.payload),
            }

    @router.get("/runs/{run_id}/methods.docx")
    def methods_docx(run_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            methods_text = render_methods(session, run)
        payload = build_docx(
            [
                {"kind": "heading", "text": "Methods"},
                *(
                    {"kind": "paragraph", "text": paragraph}
                    for paragraph in methods_text.split("\n\n")
                    if paragraph.strip()
                ),
            ]
        )
        return Response(
            content=payload,
            media_type=_DOCX_MEDIA,
            headers={"Content-Disposition": 'attachment; filename="methods.docx"'},
        )

    return router

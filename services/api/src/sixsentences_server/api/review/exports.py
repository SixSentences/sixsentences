"""Review service: exports routes (8 operations under /runs)."""

import csv
import io
import json
import zipfile
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

import sixsentences_server
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.helpers import (
    _DOCX_MEDIA,
    _public_event_payload,
    _public_protocol_payload,
    _public_reviewer,
    _public_run_config,
    _public_usage_payload,
)
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.entitlements import _http_402, _require_capability
from sixsentences_server.api.shared.models import _build_pool, _scoped_action_pool
from sixsentences_server.api.shared.runs import _final_decisions, _owned_run
from sixsentences_server.config import get_settings
from sixsentences_server.connectors.websearch import categorize
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    Org,
    ProtocolRow,
    ReportRow,
    RunEvent,
    ScreeningDecisionRow,
    WebSourceRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    check_feature,
    plan_for_org,
    question_cost,
)
from sixsentences_server.core.models import PrismaCounts
from sixsentences_server.core.plans import Capability
from sixsentences_server.jobs import enqueue_job
from sixsentences_server.llm.base import LLMConfigError
from sixsentences_server.llm.models import ai_unavailable_message
from sixsentences_server.reporting.exports import EXTENSIONS, FORMATS, render, works_for_run
from sixsentences_server.reporting.methods import render_methods
from sixsentences_server.reporting.prisma import render_flow_svg, render_flow_text
from sixsentences_server.reporting.styles import STYLES, build_docx, format_bibliography
from sixsentences_server.reporting.synthesis import build_report
from sixsentences_server.reporting.usage import usage_for_run
from sixsentences_server.reporting.zotero import ZoteroClient, to_zotero_items

_EXPORT_MEDIA = {
    "bibtex": "application/x-bibtex",
    "ris": "application/x-research-info-systems",
    "csl": "application/json",
}


def _public_report_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Remove the private synthesis route from a report returned to clients."""
    public = dict(payload or {})
    if "model" in public:
        public["ai_generated_sections"] = bool(public.pop("model"))
    return public


class ReportRequest(BaseModel):
    force: bool = False


class ZoteroSync(BaseModel):
    api_key: str = Field(max_length=200)
    library_type: str = Field(default="user", max_length=10)
    library_id: str = Field(max_length=64)
    included_only: bool = True


def build_router(ctx: AppContext) -> APIRouter:
    """Register the exports routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/runs/{run_id}/acquire", status_code=202)
    def collect_run_pdfs(
        run_id: str,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Collect open-access PDFs for the run's included works, after the
        fact. Open-access sources only — paywalled papers stay linked, never
        downloaded; every stored file records its legal basis."""
        from sixsentences_server.api.library.jobs import _acquire_documents

        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if run.status != "completed":
                raise HTTPException(409, "PDFs are collected once a run has completed")
            org = session.get(Org, ctx.org_id)
            assert org is not None
            if not plan_for_org(org).full_text_acquisition:
                raise _http_402(
                    EntitlementError(
                        f"{plan_for_org(org).name} does not include full-text acquisition",
                        code="capability_disabled",
                    )
                )
            resolved_id = run.id
        enqueue_job(background, _acquire_documents, resolved_id, queue_org_id=ctx.org_id)
        return {
            "run_id": resolved_id,
            "status": "collecting",
            "note": "open-access sources only",
        }

    @router.get("/runs/{run_id}/export")
    def export_run(
        run_id: str,
        format: str = "bibtex",
        included_only: bool = False,
        ctx: AuthContext = Depends(require_auth),
    ) -> Response:
        if format not in FORMATS:
            raise HTTPException(400, f"unknown format; choose from {sorted(FORMATS)}")
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            works = works_for_run(session, run.id, included_only=included_only, org_id=ctx.org_id)
            filename = f"run-{run.public_id}.{EXTENSIONS[format]}"
        text = render(works, format)
        return Response(
            content=text,
            media_type=_EXPORT_MEDIA[format],
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/runs/{run_id}/bundle.zip")
    def reproducibility_bundle(run_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        """Everything needed to document and reproduce the run as one zip:
        protocol, config, PRISMA, the full decision ledger, the audit event
        log, the methods paragraph, task-level usage, and the works list. Attach it
        to a paper as supplementary material."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if (run.config or {}).get("mode") == "ask":
                raise HTTPException(409, "ask conversations have no bundle; run a search")
            manifest = {
                "run": run.public_id,
                "question": run.question,
                "title": run.title,
                "status": run.status,
                "corpus_version": run.corpus_version,
                "config": _public_run_config(run.config),
                "created_at": run.created_at.isoformat(),
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                "generated_at": datetime.now(UTC).isoformat(),
                "generator": f"SixSentences_ {sixsentences_server.__version__}",
            }
            protocol_payload = None
            if run.protocol_id is not None:
                proto_row = session.get(ProtocolRow, run.protocol_id)
                if proto_row is not None:
                    protocol_payload = {
                        "version": proto_row.version,
                        "protocol": _public_protocol_payload(proto_row.payload),
                    }
            decisions = session.scalars(
                select(ScreeningDecisionRow)
                .where(
                    ScreeningDecisionRow.run_id == run.id,
                    ScreeningDecisionRow.org_id == ctx.org_id,
                )
                .order_by(ScreeningDecisionRow.id)
            ).all()
            decisions_csv = io.StringIO()
            writer = csv.writer(decisions_csv)
            writer.writerow(["work_id", "reviewer", "verdict", "reason", "quote"])
            for d in decisions:
                writer.writerow(
                    [
                        d.work_id,
                        _public_reviewer(d.reviewer),
                        d.verdict,
                        d.reason,
                        d.quote,
                    ]
                )
            final = _final_decisions(session, run.id, ctx.org_id)
            works = works_for_run(session, run.id, included_only=False, org_id=ctx.org_id)
            works_csv = io.StringIO()
            writer = csv.writer(works_csv)
            writer.writerow(["work_id", "doi", "title", "year", "effective_verdict"])
            for work in works:
                verdict = final[work.id].verdict if work.id in final else ""
                writer.writerow([work.id, work.doi or "", work.title, work.year or "", verdict])
            events = session.scalars(
                select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.id)
            ).all()
            events_jsonl = "\n".join(
                json.dumps(
                    {
                        "stage": e.stage,
                        "event": e.event,
                        "payload": _public_event_payload(e.payload),
                        "created_at": e.created_at.isoformat(),
                    }
                )
                for e in events
            )
            usage = usage_for_run(session, run.id, org_id=ctx.org_id)
            methods_text = render_methods(session, run)
            prisma_json = run.prisma or {}
            prisma_svg = render_flow_svg(PrismaCounts(**run.prisma)) if run.prisma else None
            prisma_txt = render_flow_text(PrismaCounts(**run.prisma)) if run.prisma else None
            filename = f"sixsentences-run-{run.public_id}-bundle.zip"
        readme = f"SixSentences_ reproducibility bundle\n====================================\n\nRun {manifest['run']}: {manifest['question']}\n\nContents:\n  manifest.json    run identity, configuration, corpus version\n  protocol.json    the frozen review protocol (criteria + query)\n  prisma.json/.svg/.txt  PRISMA 2020 flow\n  decisions.csv    the complete screening ledger (every reviewer)\n  works.csv        every identified work with its effective verdict\n  events.jsonl     the append-only audit event log\n  methods.txt      the citable methods paragraph\n  usage.json       task-level token and cost accounting\n\nReproduction: the corpus version pins the searched snapshot; the\nprotocol and executed queries are verbatim in events.jsonl. Automated\ndecisions are recorded per reviewer in decisions.csv, so the\nscreened outcome can be re-applied deterministically.\n"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("README.txt", readme)
            bundle.writestr("manifest.json", json.dumps(manifest, indent=2))
            if protocol_payload is not None:
                bundle.writestr("protocol.json", json.dumps(protocol_payload, indent=2))
            bundle.writestr("prisma.json", json.dumps(prisma_json, indent=2))
            if prisma_svg:
                bundle.writestr("prisma.svg", prisma_svg)
            if prisma_txt:
                bundle.writestr("prisma.txt", prisma_txt)
            bundle.writestr("decisions.csv", decisions_csv.getvalue())
            bundle.writestr("works.csv", works_csv.getvalue())
            bundle.writestr("events.jsonl", events_jsonl)
            bundle.writestr("methods.txt", methods_text)
            bundle.writestr(
                "usage.json",
                json.dumps(_public_usage_payload(usage.model_dump()), indent=2),
            )
        return Response(
            content=buffer.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/runs/{run_id}/web-sources")
    def get_web_sources(
        run_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        """Grey-literature web sources found for the run (NOT academic literature)."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            rows = session.scalars(
                select(WebSourceRow)
                .where(WebSourceRow.run_id == run.id, WebSourceRow.org_id == ctx.org_id)
                .order_by(WebSourceRow.score.desc())
            ).all()
            return [
                {
                    "title": s.title,
                    "url": s.url,
                    "domain": s.domain,
                    "quality": s.score,
                    "category": categorize(s.domain),
                    "snippet": s.snippet,
                }
                for s in rows
            ]

    @router.post("/runs/{run_id}/zotero")
    def sync_zotero(
        run_id: str, body: ZoteroSync, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Push a run's works into the caller's Zotero library (their own key,
        used once and not stored)."""
        if body.library_type not in ("user", "group"):
            raise HTTPException(400, "library_type must be 'user' or 'group'")
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            _require_capability(session, ctx, Capability.EXPERT_SEARCH)
            works = works_for_run(
                session, run.id, included_only=body.included_only, org_id=ctx.org_id
            )
        client = ZoteroClient(body.api_key, body.library_type, body.library_id)
        result = client.create_items(to_zotero_items(works))
        return {
            "created": result.created,
            "failed": result.failed,
            "library": body.library_id,
        }

    @router.post("/runs/{run_id}/report")
    def create_report(
        run_id: str, body: ReportRequest, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Synthesize (or return the cached) run report — the PDF's content.
        force=true writes a fresh synthesis as a new version."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if (run.config or {}).get("mode") == "ask":
                raise HTTPException(409, "ask conversations have no report; run a search")
            if run.status != "completed":
                raise HTTPException(409, "reports are written when a run completes")
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_feature(org, "chat")
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            existing = session.scalars(
                select(ReportRow)
                .where(ReportRow.run_id == run.id, ReportRow.org_id == run.org_id)
                .order_by(ReportRow.id.desc())
            ).first()
            if existing is not None and (not body.force):
                report = existing
            elif _build_pool(get_settings()) is None:
                report = build_report(session, run, None, force=body.force)
            else:
                units = question_cost(plan=plan_for_org(org)) * 2
                try:
                    with _scoped_action_pool(
                        session,
                        org,
                        action="report_synthesis",
                        resource_type="run",
                        resource_id=run.id,
                        run_id=run.id,
                        reserve_credits=units,
                    ) as pool:
                        report = build_report(session, run, pool, force=body.force)
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
                except LLMConfigError as exc:
                    raise HTTPException(503, ai_unavailable_message()) from exc
            return {
                "id": report.id,
                "created_at": report.created_at.isoformat(),
                "report": _public_report_payload(report.payload),
            }

    @router.get("/runs/{run_id}/report")
    def get_report(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            report = session.scalars(
                select(ReportRow)
                .where(ReportRow.run_id == run.id, ReportRow.org_id == ctx.org_id)
                .order_by(ReportRow.id.desc())
            ).first()
            if report is None:
                raise HTTPException(404, "no report yet; POST to synthesize one")
            return {
                "id": report.id,
                "created_at": report.created_at.isoformat(),
                "report": _public_report_payload(report.payload),
            }

    @router.get("/runs/{run_id}/bibliography")
    def styled_bibliography(
        run_id: str,
        style: str = "apa",
        format: str = "text",
        included_only: bool = True,
        ctx: AuthContext = Depends(require_auth),
    ) -> Response:
        """The run's works as a formatted reference list (APA 7 / IEEE /
        Harvard) — the Word bridge for everyone who does not live in BibTeX."""
        if style not in STYLES:
            raise HTTPException(400, f"unknown style; choose from {sorted(STYLES)}")
        if format not in ("text", "docx"):
            raise HTTPException(400, "format must be text or docx")
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            works = works_for_run(session, run.id, included_only=included_only, org_id=ctx.org_id)
        entries = format_bibliography(works, style)
        if format == "text":
            return Response(content="\n\n".join(entries), media_type="text/plain; charset=utf-8")
        payload = build_docx(
            [
                {"kind": "heading", "text": "References"},
                {"kind": "references", "entries": entries},
            ]
        )
        return Response(
            content=payload,
            media_type=_DOCX_MEDIA,
            headers={"Content-Disposition": f'attachment; filename="references-{style}.docx"'},
        )

    return router

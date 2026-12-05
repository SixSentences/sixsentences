"""Review service: extraction routes (8 operations under /runs)."""

import csv
import io
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.helpers import _DOCX_MEDIA
from sixsentences_server.api.shared.agent_turns import _begin_specialist_chat_start
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.entitlements import _http_402
from sixsentences_server.api.shared.runs import _final_decisions, _owned_run
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    BackgroundJobRow,
    CapacityReservationRow,
    DocumentRow,
    ExtractionRow,
    Org,
    RunEvent,
    WorkRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    begin_ai_action,
    check_capability,
    extraction_cost,
    plan_for_org,
    release_stale_ai_actions,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.jobs import enqueue_job
from sixsentences_server.llm.providers import available_specs
from sixsentences_server.reporting.extraction import DEFAULT_FIELDS, render_extraction_tex
from sixsentences_server.reporting.styles import build_docx


class ExtractionRequest(BaseModel):
    """Fields for the evidence table; empty -> the standard charting set."""

    fields: list[str] = Field(default=[], max_length=12)
    force: bool = False


class ExtractionEdit(BaseModel):
    field: str = Field(min_length=1, max_length=60)
    value: str = Field(max_length=2000)


class ExtractionSchemaUpdate(BaseModel):
    name: str = Field(default="Review extraction", min_length=1, max_length=120)
    fields: list[str] = Field(min_length=1, max_length=12)
    reviewer_mode: str = Field(default="single", pattern="^(single|double|blinded)$")
    instructions: str = Field(default="", max_length=4000)


class ExtractionReviewUpdate(BaseModel):
    field: str = Field(min_length=1, max_length=60)
    round: int = Field(default=1, ge=1, le=2)
    verdict: str = Field(
        default="confirmed", pattern="^(confirmed|corrected|needs_attention|conflict)$"
    )
    value: str | None = Field(default=None, max_length=2000)
    note: str = Field(default="", max_length=4000)


def get_extraction(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    """The evidence table: one row per included work, cell values backed
    by verified quotes wherever the text supports them."""
    with db_session() as session:
        run = _owned_run(session, run_id, ctx)
        rows = session.scalars(
            select(ExtractionRow)
            .where(ExtractionRow.run_id == run.id, ExtractionRow.org_id == ctx.org_id)
            .order_by(ExtractionRow.id)
        ).all()
        configured_schema = dict((run.config or {}).get("extraction_schema") or {})
        if not rows:
            return {
                "status": "none",
                "is_running": False,
                "unfinished_count": 0,
                "failed_count": 0,
                "fields": list(configured_schema.get("fields") or []),
                "schema": {
                    "name": configured_schema.get("name") or "Review extraction",
                    "fields": list(configured_schema.get("fields") or list(DEFAULT_FIELDS)),
                    "reviewer_mode": configured_schema.get("reviewer_mode") or "single",
                    "instructions": configured_schema.get("instructions") or "",
                },
                "summary": {
                    "works": 0,
                    "completed": 0,
                    "reviewed_cells": 0,
                    "total_cells": 0,
                    "conflicts": 0,
                },
                "rows": [],
            }
        active_actions = session.scalars(
            select(CapacityReservationRow).where(
                CapacityReservationRow.org_id == ctx.org_id,
                CapacityReservationRow.run_id == run.id,
                CapacityReservationRow.action == "extraction",
                CapacityReservationRow.resource_type == "run_extraction",
                CapacityReservationRow.resource_id == str(run.id),
                CapacityReservationRow.status == "active",
            )
        ).all()
        extraction_jobs = (
            session.scalars(
                select(BackgroundJobRow).where(
                    BackgroundJobRow.org_id == ctx.org_id,
                    BackgroundJobRow.task == "_execute_extraction",
                )
            ).all()
            if active_actions
            else []
        )
        is_running = False
        now = datetime.now(UTC)
        for action in active_actions:
            matching_jobs = [
                job
                for job in extraction_jobs
                if len(job.args or []) >= 3
                and str(job.args[0]) == str(run.id)
                and (job.args[2] == action.action_id)
            ]
            if matching_jobs:
                is_running = any(job.status in {"queued", "running"} for job in matching_jobs)
            else:
                created = action.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=UTC)
                is_running = (now - created).total_seconds() <= 3600
            if is_running:
                break
        fields: list[str] = []
        for row in rows:
            for key in row.payload or {}:
                if key not in fields:
                    fields.append(key)
        titles = {
            w.id: w
            for w in session.scalars(
                select(WorkRow).where(WorkRow.id.in_([r.work_id for r in rows]))
            ).all()
        }
        documents = {
            row.work_id: row
            for row in session.scalars(
                select(DocumentRow)
                .where(
                    DocumentRow.run_id == run.id,
                    DocumentRow.org_id == ctx.org_id,
                    DocumentRow.work_id.in_([r.work_id for r in rows]),
                )
                .order_by(DocumentRow.id)
            ).all()
        }
        status = "done"
        if any(r.status == "pending" for r in rows):
            status = "pending"
        elif all(r.status == "failed" for r in rows):
            status = "failed"
        resolved_fields = fields or list(configured_schema.get("fields") or list(DEFAULT_FIELDS))
        cells = [
            cell for row in rows for cell in (row.payload or {}).values() if isinstance(cell, dict)
        ]
        return {
            "status": status,
            "is_running": is_running,
            "unfinished_count": sum(row.status != "done" for row in rows),
            "failed_count": sum(row.status == "failed" for row in rows),
            "fields": resolved_fields,
            "schema": {
                "name": configured_schema.get("name") or "Review extraction",
                "fields": list(configured_schema.get("fields") or resolved_fields),
                "reviewer_mode": configured_schema.get("reviewer_mode") or "single",
                "instructions": configured_schema.get("instructions") or "",
            },
            "summary": {
                "works": len(rows),
                "completed": sum(row.status == "done" for row in rows),
                "reviewed_cells": sum(
                    cell.get("review_status") in {"confirmed", "corrected"} for cell in cells
                ),
                "total_cells": len(rows) * len(resolved_fields),
                "conflicts": sum(cell.get("review_status") == "conflict" for cell in cells),
            },
            "rows": [
                {
                    "work_id": r.work_id,
                    "title": titles[r.work_id].title if r.work_id in titles else r.work_id,
                    "year": titles[r.work_id].year if r.work_id in titles else None,
                    "document_id": documents[r.work_id].id if r.work_id in documents else None,
                    "status": r.status,
                    "payload": r.payload or {},
                }
                for r in rows
            ],
        }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the extraction routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/runs/{run_id}/extraction", status_code=202)
    def start_extraction(
        run_id: str,
        body: ExtractionRequest,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Schedule the evidence table: per included work the model fills the
        extraction fields with quote-verified values (full text when acquired,
        abstract fallback). Capacity follows the number of works processed."""
        from sixsentences_server.api.review.jobs import _execute_extraction

        with db_session() as session:
            _begin_specialist_chat_start(session)
            session.scalar(select(Org.id).where(Org.id == ctx.org_id).with_for_update())
            run = _owned_run(session, run_id, ctx)
            if run.status != "completed":
                raise HTTPException(409, "the run must be completed first")
            if not available_specs():
                raise HTTPException(409, "no model provider configured")
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_capability(org, Capability.DEEP_REVIEW)
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            release_stale_ai_actions(session, org.id)
            active_extraction = session.scalar(
                select(CapacityReservationRow.id).where(
                    CapacityReservationRow.org_id == org.id,
                    CapacityReservationRow.action == "extraction",
                    CapacityReservationRow.resource_type == "run_extraction",
                    CapacityReservationRow.resource_id == str(run.id),
                    CapacityReservationRow.status == "active",
                )
            )
            if active_extraction is not None:
                raise HTTPException(409, "An evidence extraction is already in progress.")
            final = _final_decisions(session, run.id, ctx.org_id)
            included_ids = [work_id for work_id, d in final.items() if d.verdict == "include"]
            if not included_ids:
                raise HTTPException(409, "no included works to extract from")
            configured_schema = dict((run.config or {}).get("extraction_schema") or {})
            configured_fields = list(configured_schema.get("fields") or [])
            fields = (
                [f.strip().lower().replace(" ", "_") for f in body.fields if f.strip()]
                or configured_fields
                or list(DEFAULT_FIELDS)
            )
            fields = list(dict.fromkeys(fields))[:12]
            if body.fields or not configured_schema:
                run.config = {
                    **(run.config or {}),
                    "extraction_schema": {
                        "name": configured_schema.get("name") or "Review extraction",
                        "fields": fields,
                        "reviewer_mode": configured_schema.get("reviewer_mode") or "single",
                        "instructions": configured_schema.get("instructions") or "",
                        "updated_at": datetime.now(UTC).isoformat(),
                    },
                }
            scheduled_ids: list[str] = []
            for work_id in included_ids:
                existing = session.scalar(
                    select(ExtractionRow).where(
                        ExtractionRow.run_id == run.id, ExtractionRow.work_id == work_id
                    )
                )
                if existing is None:
                    session.add(ExtractionRow(org_id=ctx.org_id, run_id=run.id, work_id=work_id))
                    scheduled_ids.append(work_id)
                elif existing.status != "done" or body.force:
                    existing.status = "pending"
                    scheduled_ids.append(work_id)
            scheduled = len(scheduled_ids)
            if scheduled:
                plan = plan_for_org(org)
                capacity_costs = [extraction_cost(count, plan) for count in range(scheduled + 1)]
                try:
                    cost_action = begin_ai_action(
                        session,
                        org,
                        action="extraction",
                        resource_type="run_extraction",
                        resource_id=run.id,
                        run_id=run.id,
                        reserve_credits=capacity_costs[-1],
                    )
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
                enqueue_job(
                    background,
                    _execute_extraction,
                    run.id,
                    fields,
                    cost_action.action_id,
                    work_ids=scheduled_ids,
                    capacity_costs=capacity_costs,
                    session=session,
                    queue_org_id=ctx.org_id,
                )
        return {"scheduled": scheduled, "fields": fields}

    router.get("/runs/{run_id}/extraction")(get_extraction)

    @router.patch("/runs/{run_id}/extraction/{work_id}")
    def edit_extraction_cell(
        run_id: str,
        work_id: str,
        body: ExtractionEdit,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Human override of one cell: the reviewer vouches for the value, so
        it counts as verified and is marked as a human edit."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            row = session.scalar(
                select(ExtractionRow).where(
                    ExtractionRow.run_id == run.id,
                    ExtractionRow.work_id == work_id,
                    ExtractionRow.org_id == ctx.org_id,
                )
            )
            if row is None:
                raise HTTPException(404, "no extraction for that work")
            payload = dict(row.payload or {})
            payload[body.field] = {
                "value": body.value.strip(),
                "quote": "",
                "page": None,
                "verified": True,
                "source": "human",
            }
            row.payload = payload
            return {
                "work_id": work_id,
                "field": body.field,
                "payload": payload[body.field],
            }

    @router.patch("/runs/{run_id}/extraction-schema")
    def update_extraction_schema(
        run_id: str,
        body: ExtractionSchemaUpdate,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Persist the run's charting contract independently from an AI pass."""
        fields = [field.strip().lower().replace(" ", "_") for field in body.fields if field.strip()]
        fields = list(dict.fromkeys(fields))
        if not fields:
            raise HTTPException(422, "add at least one extraction field")
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            schema = {
                "name": body.name.strip(),
                "fields": fields,
                "reviewer_mode": body.reviewer_mode,
                "instructions": body.instructions.strip(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
            run.config = {**(run.config or {}), "extraction_schema": schema}
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run.id,
                    stage="report",
                    event="extraction_schema_updated",
                    payload={
                        "name": schema["name"],
                        "fields": fields,
                        "reviewer_mode": body.reviewer_mode,
                    },
                )
            )
            return schema

    @router.patch("/runs/{run_id}/extraction/{work_id}/review")
    def review_extraction_cell(
        run_id: str,
        work_id: str,
        body: ExtractionReviewUpdate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Record a human extraction review without erasing the AI provenance."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            row = session.scalar(
                select(ExtractionRow).where(
                    ExtractionRow.run_id == run.id,
                    ExtractionRow.work_id == work_id,
                    ExtractionRow.org_id == ctx.org_id,
                )
            )
            if row is None:
                raise HTTPException(404, "no extraction for that work")
            payload = dict(row.payload or {})
            cell = dict(payload.get(body.field) or {})
            if not cell:
                raise HTTPException(404, "extraction field not found")
            review = {
                "round": body.round,
                "verdict": body.verdict,
                "value": body.value.strip()
                if body.value is not None
                else str(cell.get("value") or ""),
                "note": body.note.strip(),
                "reviewer_user_id": ctx.user_id,
                "reviewed_at": datetime.now(UTC).isoformat(),
            }
            reviews = [
                item
                for item in list(cell.get("reviews") or [])
                if int(item.get("round") or 0) != body.round
            ]
            reviews.append(review)
            reviews.sort(key=lambda item: int(item.get("round") or 0))
            cell["reviews"] = reviews
            cell["review_status"] = body.verdict
            if body.value is not None and body.verdict in {"corrected", "confirmed"}:
                cell["value"] = body.value.strip()
                cell["source"] = "human"
                cell["verified"] = True
            if body.round == 2 and len(reviews) > 1:
                first_value = str(reviews[0].get("value") or "").strip()
                second_value = str(review.get("value") or "").strip()
                if first_value != second_value and body.verdict == "confirmed":
                    cell["review_status"] = "conflict"
            payload[body.field] = cell
            row.payload = payload
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run.id,
                    stage="report",
                    event="extraction_cell_reviewed",
                    payload={
                        "work_id": work_id,
                        "field": body.field,
                        "round": body.round,
                        "verdict": cell["review_status"],
                    },
                )
            )
            return {"work_id": work_id, "field": body.field, "payload": cell}

    @router.get("/runs/{run_id}/extraction.csv")
    def extraction_csv(run_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        table = get_extraction(run_id, ctx)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["work_id", "title", "year", *table["fields"]])
        for row in table["rows"]:
            writer.writerow(
                [row["work_id"], row["title"], row["year"] or ""]
                + [(row["payload"].get(field) or {}).get("value", "") for field in table["fields"]]
            )
        return Response(
            content=buffer.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="evidence-table.csv"'},
        )

    @router.get("/runs/{run_id}/extraction.docx")
    def extraction_docx(run_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        table = get_extraction(run_id, ctx)
        headers = [
            "Study",
            "Year",
            *[f.replace("_", " ").title() for f in table["fields"]],
        ]
        rows = [
            [
                row["title"],
                str(row["year"] or ""),
                *[
                    str((row["payload"].get(field) or {}).get("value", ""))
                    for field in table["fields"]
                ],
            ]
            for row in table["rows"]
        ]
        payload = build_docx(
            [
                {"kind": "heading", "text": "Evidence table"},
                {"kind": "table", "headers": headers, "rows": rows},
            ]
        )
        return Response(
            content=payload,
            media_type=_DOCX_MEDIA,
            headers={"Content-Disposition": 'attachment; filename="evidence-table.docx"'},
        )

    @router.get("/runs/{run_id}/extraction.tex")
    def extraction_tex(run_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        table = get_extraction(run_id, ctx)
        tex = render_extraction_tex(table["fields"], table["rows"])
        return Response(
            content=tex,
            media_type="application/x-tex",
            headers={"Content-Disposition": 'attachment; filename="evidence-table.tex"'},
        )

    return router

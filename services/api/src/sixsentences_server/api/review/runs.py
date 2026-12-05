"""Review service: runs routes (20 operations under /projects, /runs, /screening-methods)."""

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.helpers import (
    _CORPUS_UNAVAILABLE_MESSAGE,
    _PUBMED_RUNTIME_UNAVAILABLE_MESSAGE,
    RunCreate,
    _create_run,
    _public_event_payload,
    _public_run_config,
    _public_usage_payload,
    _resume_config_without_unconfirmed_web_search,
)
from sixsentences_server.api.shared.auth import (
    _api_key_limiter,
    _check_api_key_scope,
    _enforce_current_user_legal_acceptance,
    _security,
    require_auth,
    require_session,
)
from sixsentences_server.api.shared.documents import _cleanup_document_checksums
from sixsentences_server.api.shared.entitlements import (
    _http_402,
    _require_public_web_search_scope,
    _require_pubmed_runtime,
)
from sixsentences_server.api.shared.http import _rate_limit_allowed
from sixsentences_server.api.shared.runs import _GENERIC_RUN_FAILURE, _delete_run_rows, _owned_run
from sixsentences_server.config import get_settings
from sixsentences_server.connectors.retractions import load_retracted_dois
from sixsentences_server.core import control
from sixsentences_server.core.auth import (
    AuthContext,
    consume_stream_ticket,
    create_stream_ticket,
    resolve_token,
)
from sixsentences_server.core.db import (
    ChatMessageRow,
    CreditEventRow,
    Org,
    Project,
    ProtocolRow,
    Run,
    RunEvent,
    RunShareRow,
    User,
    db_session,
)
from sixsentences_server.core.db import companion_paper_run_owner as _companion_paper_run_owner
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.core.entitlements import (
    EntitlementError,
    begin_ai_action,
    check_capability,
    check_feature,
    finish_ai_action,
    plan_for_org,
    question_cost,
)
from sixsentences_server.core.models import RunStatus, StageName
from sixsentences_server.core.notifications import fire_run_event
from sixsentences_server.core.plans import Capability
from sixsentences_server.core.state import is_terminal, set_status
from sixsentences_server.jobs import cancel_run_jobs, enqueue_job
from sixsentences_server.living.monitor import recheck_retractions
from sixsentences_server.llm.models import AI_NOT_CONFIGURED_MESSAGE, AUTO_ID, resolve_chat_model
from sixsentences_server.reporting.usage import usage_for_run
from sixsentences_server.screening.frameworks import review_methods

_SSE_MAX_SECONDS = 3600


def _public_run_error(value: object) -> str | None:
    """Expose only fixed product copy from a durable worker error field."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw in {
        _GENERIC_RUN_FAILURE,
        _CORPUS_UNAVAILABLE_MESSAGE,
        _PUBMED_RUNTIME_UNAVAILABLE_MESSAGE,
        AI_NOT_CONFIGURED_MESSAGE,
    }:
        return raw
    return _GENERIC_RUN_FAILURE


def _event_stream(run_id: int, org_id: int) -> Iterator[str]:
    """Server-sent events over the append-only run_events log until the run is
    terminal. Independent of the executor: the durable arq worker (H1) changes
    how a run is driven, not how its progress is streamed."""
    poll_seconds = max(0.1, min(1.0, get_settings().run_events_poll_seconds))
    last_id = 0
    waited = 0.0
    while waited <= _SSE_MAX_SECONDS:
        status: str | None = None
        batch: list[tuple[int, str, str, dict[str, Any]]] = []
        with db_session() as session:
            run = session.get(Run, run_id)
            if run is None or run.org_id != org_id:
                return
            status = run.status
            events = session.scalars(
                select(RunEvent)
                .where(RunEvent.run_id == run_id, RunEvent.id > last_id)
                .order_by(RunEvent.id)
            ).all()
            batch = [
                (
                    e.id,
                    e.stage,
                    e.event,
                    cast(dict[str, Any], _public_event_payload(e.payload)),
                )
                for e in events
            ]
        for eid, stage, event, payload in batch:
            last_id = eid
            data = json.dumps({"id": eid, "stage": stage, "event": event, "payload": payload})
            yield f"event: {event}\ndata: {data}\n\n"
        if status in ("completed", "failed", "cancelled"):
            yield f"event: done\ndata: {json.dumps({'status': status})}\n\n"
            return
        time.sleep(poll_seconds)
        waited += poll_seconds


class RunUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    project_id: int | None = None


class QuickAnswerRetryRequest(BaseModel):
    """Fresh processing consent for a failed Quick Answer retry."""

    web_search_public_data_confirmed: bool = False


def _share_url(token: str) -> str:
    return f"{get_settings().app_url}/share/r/{token}"


def build_router(ctx: AppContext) -> APIRouter:
    """Register the runs routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/screening-methods")
    def screening_methods() -> list[dict[str, Any]]:
        """Supported review frameworks and the audit behaviour they imply."""
        return review_methods()

    @router.get("/runs")
    def list_runs(
        project_id: int | None = None,
        limit: int = 200,
        ctx: AuthContext = Depends(require_auth),
    ) -> list[dict[str, Any]]:
        """The org's runs, newest first — the history/sidebar view."""
        with db_session() as session:
            stmt = select(Run).where(Run.org_id == ctx.org_id)
            if project_id is not None:
                stmt = stmt.where(Run.project_id == project_id)
            runs = [
                run
                for run in session.scalars(stmt.order_by(Run.id.desc()).limit(500)).all()
                if _run_visible_to_user(run, ctx.user_id)
            ][: max(1, min(limit, 500))]
            return [
                {
                    "id": r.id,
                    "public_id": r.public_id,
                    "project_id": r.project_id,
                    "question": r.question,
                    "title": r.title,
                    "status": r.status,
                    "created_at": r.created_at.isoformat(),
                    "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                    "prisma": r.prisma,
                    "is_demo": r.is_demo,
                }
                for r in runs
            ]

    @router.post("/runs", status_code=202)
    def create_run_unfiled(
        body: RunCreate,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Create a run outside any project folder — a chat does not have to
        belong to a project."""
        return _create_run(None, body, background, ctx)

    @router.post("/projects/{project_id}/runs", status_code=202)
    def create_run(
        project_id: int,
        body: RunCreate,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        return _create_run(project_id, body, background, ctx)

    @router.get("/runs/{run_id}")
    def get_run(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            last = session.scalars(
                select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.id.desc())
            ).first()
            return {
                "id": run.id,
                "public_id": run.public_id,
                "project_id": run.project_id,
                "status": run.status,
                "question": run.question,
                "title": run.title,
                "config": _public_run_config(run.config),
                "prisma": run.prisma,
                "error": _public_run_error(run.error),
                "is_demo": run.is_demo,
                "created_at": run.created_at.isoformat(),
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                "last_event": {"stage": last.stage, "event": last.event} if last else None,
            }

    @router.get("/runs/{run_id}/events")
    def get_run_events(
        run_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            events = session.scalars(
                select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.id)
            ).all()
            return [
                {
                    "id": e.id,
                    "stage": e.stage,
                    "event": e.event,
                    "payload": _public_event_payload(e.payload),
                    "created_at": e.created_at.isoformat(),
                }
                for e in events
            ]

    @router.post("/runs/{run_id}/events/ticket")
    def create_run_stream_ticket(
        run_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> JSONResponse:
        """Mint a two-minute, one-use ticket for the native EventSource client."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            ticket = create_stream_ticket(session, ctx.user_id, run.id)
        return JSONResponse(
            {"ticket": ticket, "expires_in": 120}, headers={"Cache-Control": "no-store"}
        )

    @router.get("/runs/{run_id}/events/stream")
    def stream_run_events(
        run_id: str,
        ticket: str | None = None,
        credentials: HTTPAuthorizationCredentials | None = Depends(_security),
    ) -> StreamingResponse:
        """Live progress as server-sent events until the run is terminal. The
        browser EventSource API cannot set an Authorization header, so it first
        exchanges the session for a short-lived, run-bound, one-use ticket."""
        resolved_id: int
        org_id: int
        with db_session() as session:
            run_lookup: str | int = run_id
            required_scope: str | None = None
            if credentials is not None:
                ctx = resolve_token(session, credentials.credentials)
                if ctx is None:
                    raise HTTPException(401, "invalid or expired token")
                required_scope = _check_api_key_scope(ctx, "GET", "/runs/{run_id}/events/stream")
            elif ticket is not None:
                run_ref = str(run_id)
                numeric_run_id: int | None
                if run_ref.isdigit():
                    numeric_run_id = int(run_ref)
                else:
                    numeric_run_id = session.scalar(select(Run.id).where(Run.public_id == run_ref))
                    if numeric_run_id is None:
                        raise HTTPException(401, "invalid or expired stream ticket")
                ctx = consume_stream_ticket(session, ticket, numeric_run_id)
                if ctx is None:
                    raise HTTPException(401, "invalid or expired stream ticket")
                run_lookup = numeric_run_id
            else:
                raise HTTPException(401, "authentication required")
            user = session.get(User, ctx.user_id)
            if user is None:
                raise HTTPException(401, "invalid or expired token")
            _enforce_current_user_legal_acceptance(user, "GET", "/runs/{run_id}/events/stream")
            if ctx.token_kind == "api_key":
                org = session.get(Org, ctx.org_id)
                if org is None:
                    raise HTTPException(401, "invalid or expired token")
                product_route = (required_scope or "").startswith(("companion:", "capture:"))
                if not product_route:
                    try:
                        check_feature(org, "api_access")
                    except EntitlementError as exc:
                        raise _http_402(exc) from exc
                if not _rate_limit_allowed(_api_key_limiter, str(ctx.token_id)):
                    raise HTTPException(
                        429,
                        {
                            "code": "api_key_rate_limited",
                            "message": "This API key exceeded 120 requests per minute.",
                        },
                        headers={"Retry-After": "60"},
                    )
            run = _owned_run(session, run_lookup, ctx)
            resolved_id = run.id
            org_id = ctx.org_id
        return StreamingResponse(
            _event_stream(resolved_id, org_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.patch("/runs/{run_id}")
    def rename_run(
        run_id: str, body: RunUpdate, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Set the run's display title and/or move it to another project.
        The question is the immutable audit record and never changes."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if body.title is not None:
                run.title = body.title.strip() or None
            if body.project_id is not None:
                project = session.get(Project, body.project_id)
                if project is None or project.org_id != ctx.org_id:
                    raise HTTPException(404, "project not found")
                run.project_id = project.id
            return {"id": run.id, "title": run.title, "project_id": run.project_id}

    @router.delete("/runs")
    def delete_all_runs(ctx: AuthContext = Depends(require_session)) -> dict[str, Any]:
        """Wipe the workspace's entire chat and search history in one stroke
        (the settings 'delete all chats' action). Projects stay, emptied.
        Session-only: an API key must not be able to erase the history."""
        removable_checksums: set[str] = set()
        with db_session() as session:
            runs = [
                run
                for run in session.scalars(select(Run).where(Run.org_id == ctx.org_id)).all()
                if _run_visible_to_user(run, ctx.user_id)
            ]
            active = [r for r in runs if r.status == "running"]
            for run in active:
                control.request(run.id, control.CANCEL, org_id=run.org_id, session=session)
                cancel_run_jobs(session, run.id)
            for run in runs:
                removable_checksums.update(_delete_run_rows(session, run))
            session.execute(delete(ProtocolRow).where(ProtocolRow.org_id == ctx.org_id))
            deleted_runs = len(runs)
        _cleanup_document_checksums(removable_checksums)
        return {"deleted_runs": deleted_runs}

    @router.delete("/runs/{run_id}")
    def delete_run(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if run.status == "running":
                control.request(run.id, control.CANCEL, org_id=run.org_id, session=session)
                cancel_run_jobs(session, run.id)
            deleted_id = run.id
            removable_checksums = _delete_run_rows(session, run)
        _cleanup_document_checksums(removable_checksums)
        return {"deleted": deleted_id}

    @router.post("/runs/{run_id}/cancel")
    def cancel_run(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """Terminate a run and fence every run-scoped worker immediately."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            locked_run = control.lock_run(session, run.id, org_id=ctx.org_id)
            if locked_run is None:
                raise HTTPException(404, "run not found")
            run = locked_run
            if run.status == RunStatus.CANCELLED:
                return {
                    "run_id": run.id,
                    "control": "cancel",
                    "status": RunStatus.CANCELLED.value,
                    "cancelled_jobs": 0,
                }
            if is_terminal(run.status):
                raise HTTPException(409, f"run already {run.status}")
            resolved_id = run.id
            control.request(resolved_id, control.CANCEL, org_id=ctx.org_id, session=session)
            cancelled_jobs = cancel_run_jobs(session, resolved_id)
            set_status(run, RunStatus.CANCELLED)
            run.finished_at = datetime.now(UTC)
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run.id,
                    stage=StageName.REPORT.value,
                    event="run_cancelled",
                    payload={"control": "user", "cancelled_jobs": cancelled_jobs},
                )
            )
            action_id = str((run.config or {}).get("cost_action_id") or "")
            if action_id:
                finish_ai_action(session, action_id, status="cancelled")
        return {
            "run_id": resolved_id,
            "control": "cancel",
            "status": RunStatus.CANCELLED.value,
            "cancelled_jobs": cancelled_jobs,
        }

    @router.post("/runs/{run_id}/pause")
    def pause_run(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """Pause a running run at its next checkpoint; the work so far is kept."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            locked_run = control.lock_run(session, run.id, org_id=ctx.org_id)
            if locked_run is None:
                raise HTTPException(404, "run not found")
            run = locked_run
            if run.status != "running":
                raise HTTPException(409, f"only a running run can be paused (is {run.status})")
            resolved_id = run.id
            control.request(resolved_id, control.PAUSE, org_id=ctx.org_id, session=session)
        return {"run_id": resolved_id, "control": "pause"}

    @router.post("/runs/{run_id}/resume", status_code=202)
    def resume_paused_run(
        run_id: str,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Resume a paused run — it continues, skipping the work already done."""
        from sixsentences_server.api.review.jobs import _resume_paused

        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            locked_run = control.lock_run(session, run.id, org_id=ctx.org_id)
            if locked_run is None:
                raise HTTPException(404, "run not found")
            run = locked_run
            if run.status != "paused":
                raise HTTPException(409, f"only a paused run can be resumed (is {run.status})")
            config = _resume_config_without_unconfirmed_web_search(session, run)
            _require_pubmed_runtime(bool(config.get("pubmed")))
            resolved_id = run.id
            control_request_id = control.clear(resolved_id, org_id=ctx.org_id, session=session)
            if control_request_id is None:
                raise HTTPException(409, "cancelled runs cannot be resumed")
            enqueue_job(
                background,
                _resume_paused,
                resolved_id,
                control_request_id=control_request_id,
                session=session,
                queue_org_id=ctx.org_id,
            )
        return {"run_id": resolved_id, "status": "resuming"}

    @router.post("/runs/{run_id}/retry", status_code=202)
    def retry_failed_ask_run(
        run_id: str,
        background: BackgroundTasks,
        body: QuickAnswerRetryRequest | None = None,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Retry one failed Quick Answer without charging its base question twice.

        The run id, attachments and audit events remain stable. Partial tool
        and assistant rows from the failed attempt are removed so the retried
        conversation cannot display two contradictory timelines. Provider
        spend remains in the cost ledger and the retry gets a fresh bounded
        action budget.
        """
        from sixsentences_server.api.assistant.jobs import _execute_ask

        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if run.status != RunStatus.FAILED.value:
                raise HTTPException(409, f"only a failed run can be retried (is {run.status})")
            config = dict(run.config or {})
            if config.get("mode") != "ask":
                raise HTTPException(409, "only failed Quick Answers can be retried")
            retry_uses_web_search = bool(config.get("web_search"))
            _require_public_web_search_scope(
                retry_uses_web_search,
                bool(body and body.web_search_public_data_confirmed),
            )
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_feature(org, "chat")
                if retry_uses_web_search:
                    check_capability(org, Capability.DEEP_REVIEW)
                model = resolve_chat_model(str(config.get("model") or AUTO_ID), allow_locked=True)
                question_already_charged = bool(
                    session.scalar(
                        select(func.count())
                        .select_from(CreditEventRow)
                        .where(
                            CreditEventRow.run_id == run.id,
                            CreditEventRow.action == "question",
                        )
                    )
                )
                question_units = 0
                if not question_already_charged:
                    question_units = int(config.get("question_reserved_units") or 0)
                    if question_units <= 0:
                        question_units = question_cost(
                            model.multiplier,
                            plan=plan_for_org(org),
                            input_chars=len(run.question),
                        )
                cost_action = begin_ai_action(
                    session,
                    org,
                    action="question",
                    resource_type="run",
                    resource_id=run.id,
                    run_id=run.id,
                    reserve_credits=question_units,
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            retry_count = max(0, int(config.get("retry_count") or 0)) + 1
            set_status(run, RunStatus.PENDING)
            run.error = None
            run.finished_at = None
            run.config = {
                **config,
                "model": model.id,
                "cost_action_id": cost_action.action_id,
                "question_reserved_units": question_units,
                "retry_count": retry_count,
                "web_search_public_data_confirmed": bool(
                    retry_uses_web_search and body and body.web_search_public_data_confirmed
                ),
            }
            session.execute(delete(ChatMessageRow).where(ChatMessageRow.run_id == run.id))
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run.id,
                    stage=StageName.REPORT.value,
                    event="run_retry_requested",
                    payload={"attempt": retry_count + 1},
                )
            )
            resolved_id = run.id
            public_id = run.public_id
            control.clear(resolved_id, org_id=ctx.org_id, session=session)
            enqueue_job(
                background,
                _execute_ask,
                resolved_id,
                model.id,
                session=session,
                queue_org_id=ctx.org_id,
                timeout_seconds=900,
                max_attempts=1,
            )
        return {"run_id": resolved_id, "public_id": public_id, "status": "pending"}

    @router.get("/runs/{run_id}/usage")
    def get_run_usage(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            usage = usage_for_run(session, run.id, org_id=ctx.org_id).model_dump()
            return _public_usage_payload(usage)

    @router.get("/runs/{run_id}/share")
    def get_run_share(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            share = session.scalar(select(RunShareRow).where(RunShareRow.run_id == run.id))
            return {
                "shared": share is not None,
                "token": share.token if share else None,
                "url": _share_url(share.token) if share else None,
            }

    @router.post("/runs/{run_id}/share", status_code=201)
    def create_run_share(
        run_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Mint (or return) the public read-only link to this run's record."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            if _companion_paper_run_owner(run) is not None:
                raise HTTPException(409, "Private Companion paper chats cannot be shared")
            if run.status != "completed":
                raise HTTPException(409, "share once the run is completed")
            share = session.scalar(select(RunShareRow).where(RunShareRow.run_id == run.id))
            if share is None:
                share = RunShareRow(org_id=ctx.org_id, run_id=run.id, created_by=ctx.user_id)
                session.add(share)
                session.flush()
            return {"token": share.token, "url": _share_url(share.token)}

    @router.delete("/runs/{run_id}/share")
    def delete_run_share(
        run_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            share = session.scalar(select(RunShareRow).where(RunShareRow.run_id == run.id))
            if share is not None:
                session.delete(share)
            return {"ok": True}

    @router.post("/runs/{run_id}/recheck")
    def recheck_run(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """Re-check the run's included works against the current retraction set —
        the living-review alert ('N of your references have been retracted')."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            delta = recheck_retractions(session, run, load_retracted_dois(get_settings().data_dir))
            if delta.newly_retracted:
                session.add(
                    RunEvent(
                        org_id=run.org_id,
                        run_id=run.id,
                        stage="integrity",
                        event="retraction_recheck",
                        payload=delta.model_dump(),
                    )
                )
                fire_run_event(
                    session,
                    run.org_id,
                    "run.retraction_alert",
                    {"run_id": run.id, "newly_retracted": delta.newly_retracted},
                )
            return delta.model_dump()

    return router

"""Review service: helpers helpers."""

import contextlib
import hashlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime
from typing import Any

from fastapi import BackgroundTasks, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.pdf import extract_page_texts
from sixsentences_server.acquisition.store import LocalDocumentStore
from sixsentences_server.api.shared.documents import _capture_transaction_lock
from sixsentences_server.api.shared.entitlements import (
    _http_402,
    _require_public_web_search_scope,
    _require_pubmed_runtime,
    _require_web_search_runtime,
)
from sixsentences_server.api.shared.models import _build_scoped_pool, _resolve_chat_model_for
from sixsentences_server.api.shared.runs import _attach_documents, _owned_run, _recover_failed_run
from sixsentences_server.chat.service import (
    explicit_paper_discovery_request,
    explicit_web_research_request,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    CapacityReservationRow,
    ClaimEvidenceRow,
    DocumentRow,
    EvidenceClaimRow,
    ExtractionRow,
    ImportBatchRow,
    Org,
    Project,
    Run,
    RunEvent,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    action_budget,
    begin_ai_action,
    capacity_budget_for_org,
    check_can_create_run,
    configure_search_capacity,
    consume_action_capacity,
    effective_works_cap,
    finish_ai_action,
    question_cost,
)
from sixsentences_server.core.models import ReviewProtocol, RunStatus, StageName, WorkRecord
from sixsentences_server.core.state import is_terminal, set_status
from sixsentences_server.evals.quality import current_git_revision
from sixsentences_server.jobs import enqueue_job
from sixsentences_server.llm.base import BudgetExceededError
from sixsentences_server.pipeline.run import SNOWBALL_ROUNDS
from sixsentences_server.reporting.exports import works_for_run
from sixsentences_server.reporting.extraction import extract_for_work


def _confirmed_persisted_web_search(config: dict[str, Any] | None) -> bool:
    """Return the only persisted state that may authorize Sonar execution."""
    value = config or {}
    return bool(value.get("web_search") and value.get("web_search_public_data_confirmed"))


def _protocol_web_search_scope_sha256(question: str, protocol: ReviewProtocol) -> str:
    """Bind a protocol-gate acknowledgement to the exact visible scope."""
    canonical = json.dumps(
        {
            "question": question,
            "protocol": protocol.model_dump(mode="json", exclude={"synthesized_by"}),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _confirmed_protocol_web_search(
    config: dict[str, Any] | None, *, question: str, protocol: ReviewProtocol
) -> bool:
    """Require a fresh acknowledgement bound to this approved protocol."""
    value = config or {}
    recorded = str(value.get("web_search_protocol_scope_sha256") or "")
    expected = _protocol_web_search_scope_sha256(question, protocol)
    return bool(
        _confirmed_persisted_web_search(value)
        and recorded
        and secrets.compare_digest(recorded, expected)
    )


def _resume_config_without_unconfirmed_web_search(session: Session, run: Run) -> dict[str, Any]:
    """Migrate legacy resumptions to scholarly-only retrieval, fail closed."""
    config = dict(run.config or {})
    if not config.get("web_search") or _confirmed_persisted_web_search(config):
        return config
    config["web_search"] = False
    run.config = config
    session.add(
        RunEvent(
            org_id=run.org_id,
            run_id=run.id,
            stage="web_search",
            event="web_search_skipped",
            payload={
                "reason": "A fresh public-data confirmation was not recorded for this run.",
                "resume_scope": "scholarly_sources_only",
            },
        )
    )
    return config


def _uses_expert_query(query: str | None) -> bool:
    """Detect explicit Boolean/field syntax while keeping plain keyword searches free."""
    if not query:
        return False
    return bool(re.search("\\b(?:AND|OR|NOT)\\b|(?:title|abstract|author|doi):|[()*]", query))


_CORPUS_UNAVAILABLE_MESSAGE = (
    "Scholarly search is still being prepared on this server. Please try again in a few minutes."
)


_PUBMED_RUNTIME_UNAVAILABLE_MESSAGE = (
    "PubMed discovery became unavailable before this search could run. "
    "Please retry after it is enabled again."
)


class _PubMedRuntimeUnavailableError(RuntimeError):
    """Internal fail-closed signal for a requested PubMed search arm."""


def _public_synthesis_method(value: object) -> str:
    """Reduce internal routing metadata to a user-safe provenance label."""
    raw = str(value or "").strip().lower()
    if raw == "user":
        return "user"
    if raw == "heuristic":
        return "heuristic"
    return "automated"


def _public_protocol_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    public = dict(payload or {})
    public["synthesized_by"] = _public_synthesis_method(public.get("synthesized_by"))
    return public


def _public_reviewer(value: object) -> str:
    """Expose the review role without leaking the internal provider route."""
    reviewer = str(value or "")
    if reviewer.startswith("human:"):
        return reviewer
    if reviewer.startswith("fulltext:"):
        return "full-text-review"
    if reviewer.startswith("adjudicator:"):
        return "independent-adjudication"
    if reviewer.startswith("ensemble"):
        return reviewer
    return "automated-review"


def _public_usage_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep task-level usage while hiding the private provider topology."""
    public = dict(payload)
    public.pop("by_provider", None)
    return public


def _public_event_payload(payload: object) -> object:
    """Keep provider/model routing in the private ledger, never in client events."""
    if isinstance(payload, list):
        return [_public_event_payload(item) for item in payload]
    if not isinstance(payload, dict):
        return payload
    public: dict[str, Any] = {}
    for key, value in payload.items():
        if key in {
            "provider",
            "model",
            "corpus_size",
            "corpus_version",
            "catalog_size",
        }:
            continue
        if key == "synthesized_by":
            public[key] = _public_synthesis_method(value)
        else:
            public[key] = _public_event_payload(value)
    return public


_DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class ClaimCreate(BaseModel):
    text: str = Field(min_length=1, max_length=12000)
    section: str = Field(default="", max_length=160)
    status: str = Field(default="draft", max_length=24)
    confidence: str = Field(default="unrated", max_length=20)
    writer_document_id: int | None = None


class ClaimPatch(BaseModel):
    text: str | None = Field(default=None, min_length=1, max_length=12000)
    section: str | None = Field(default=None, max_length=160)
    status: str | None = Field(default=None, max_length=24)
    confidence: str | None = Field(default=None, max_length=20)


class ClaimEvidenceCreate(BaseModel):
    target_type: str = Field(pattern="^(study|work|quote|dataset|analysis)$")
    target_id: str = Field(min_length=1, max_length=80)
    relationship: str = Field(
        default="supports",
        pattern="^(supports|contradicts|qualifies|mixed|indirect|outdated|retracted|corrected)$",
    )
    locator: str = Field(default="", max_length=200)
    quote: str = Field(default="", max_length=12000)
    note: str = Field(default="", max_length=8000)
    source_version: str = Field(default="", max_length=80)
    verified: bool = False


class RunCreate(BaseModel):
    question: str = Field(max_length=4000)
    mode: str = Field(default="search", pattern="^(search|ask)$")
    model: str = Field(default="auto", max_length=60)
    query: str | None = Field(default=None, max_length=4000)
    live: bool = False
    pubmed: bool = False
    screen: bool = False
    review_method: str = Field(
        default="prisma", pattern="^(prisma|cochrane|jbi|campbell|kitchenham)$"
    )
    paper_limit: int = Field(default=0, ge=0, le=100000)
    screen_limit: int = Field(default=0, ge=0, le=100000)
    acquire: bool = False
    full_text: bool = False
    year_from: int | None = Field(default=None, ge=1000, le=3000)
    year_to: int | None = Field(default=None, ge=1000, le=3000)
    peer_reviewed_only: bool = False
    web_search: bool = False
    web_search_public_data_confirmed: bool = False
    snowball: bool = False
    semantic: bool = False
    retrieval_limit: int = 100000
    exhaustive: bool = True
    canary_ids: list[str] = Field(default=[], max_length=100)
    gate_protocol: bool = False
    document_ids: list[int] = Field(default=[], max_length=20)
    import_batch_ids: list[int] = Field(default=[], max_length=10)
    parent_run_id: str | None = Field(default=None, max_length=40)

    @model_validator(mode="after")
    def validate_year_window(self) -> "RunCreate":
        """Keep every database arm on the same valid publication window."""

        if self.mode == "ask" and self.pubmed:
            raise ValueError("pubmed is only available for search runs")
        if (
            self.year_from is not None
            and self.year_to is not None
            and self.year_from > self.year_to
        ):
            raise ValueError("year_from must not exceed year_to")
        return self


def _claim_json(
    row: EvidenceClaimRow, links: list[ClaimEvidenceRow] | None = None
) -> dict[str, Any]:
    evidence = links or []
    return {
        "id": row.id,
        "public_id": row.public_id,
        "text": row.text,
        "section": row.section,
        "status": row.status,
        "confidence": row.confidence,
        "writer_document_id": row.writer_document_id,
        "support_count": sum(link.relationship == "supports" for link in evidence),
        "contradiction_count": sum(link.relationship == "contradicts" for link in evidence),
        "unverified_count": sum(not link.verified for link in evidence),
        "evidence": [
            {
                "id": link.id,
                "target_type": link.target_type,
                "target_id": link.target_id,
                "relationship": link.relationship,
                "locator": link.locator,
                "quote": link.quote,
                "note": link.note,
                "source_version": link.source_version,
                "verified": link.verified,
            }
            for link in evidence
        ],
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _create_run(
    project_id: int | None,
    body: RunCreate,
    background: BackgroundTasks,
    ctx: AuthContext,
    *,
    frozen_protocol: ReviewProtocol | None = None,
    transaction_session: Session | None = None,
) -> dict[str, Any]:
    from sixsentences_server.api.assistant.jobs import _execute_ask
    from sixsentences_server.api.review.jobs import _execute

    ask_mode = body.mode == "ask"
    requested_web_search = body.web_search or (
        ask_mode and explicit_web_research_request(body.question)
    )
    _require_web_search_runtime(requested_web_search)
    _require_pubmed_runtime(body.pubmed and not ask_mode)
    _require_public_web_search_scope(requested_web_search, body.web_search_public_data_confirmed)
    git_revision = current_git_revision()
    session_scope = (
        contextlib.nullcontext(transaction_session)
        if transaction_session is not None
        else db_session()
    )
    with session_scope as session:
        chat_model = _resolve_chat_model_for(session, ctx, body.model)
        project = None
        if project_id is not None:
            project = session.get(Project, project_id)
            if project is None or project.org_id != ctx.org_id:
                raise HTTPException(404, "project not found")
        org = session.get(Org, ctx.org_id)
        assert org is not None
        try:
            plan = check_can_create_run(
                session,
                org,
                live=(body.live or body.pubmed or body.snowball or body.semantic)
                and (not ask_mode),
                acquire=body.acquire and (not ask_mode),
                full_text=body.full_text and (not ask_mode),
                web_search=requested_web_search,
                ask=ask_mode,
                multiplier=chat_model.multiplier,
                screen=body.screen,
                snowball=body.snowball,
                semantic=body.semantic,
                exhaustive=body.exhaustive,
                input_chars=len(body.question),
                document_count=len(body.document_ids),
                import_count=len(body.import_batch_ids),
                expert_search=bool(
                    _uses_expert_query(body.query)
                    or body.year_from
                    or body.year_to
                    or body.peer_reviewed_only
                    or (body.paper_limit > 0)
                    or (body.screen_limit > 0)
                    or (body.retrieval_limit != 100000)
                    or body.pubmed
                    or body.canary_ids
                    or body.import_batch_ids
                )
                and (not ask_mode),
                gate_protocol=body.gate_protocol and (not ask_mode),
            )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        if ask_mode:
            question_units = question_cost(
                chat_model.multiplier, plan=plan, input_chars=len(body.question)
            )
            run = Run(
                org_id=ctx.org_id,
                project_id=project.id if project else None,
                question=body.question,
                status="pending",
                config={
                    "mode": "ask",
                    "model": chat_model.id,
                    "language": ctx.language,
                    "git_revision": git_revision,
                    "web_search": requested_web_search,
                    "web_search_public_data_confirmed": body.web_search_public_data_confirmed,
                },
            )
            session.add(run)
            session.flush()
            try:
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
            run.config = {
                **dict(run.config or {}),
                "cost_action_id": cost_action.action_id,
                "question_reserved_units": question_units,
            }
            _attach_documents(session, ctx, run.id, body.document_ids)
            ask_run_id = run.id
            ask_public_id = run.public_id
            enqueue_job(
                background,
                _execute_ask,
                ask_run_id,
                chat_model.id,
                session=session,
                queue_org_id=ctx.org_id,
                timeout_seconds=900,
                max_attempts=1,
            )
            queued_label = (
                "Planning a focused multi-pass search for the requested paper"
                if explicit_paper_discovery_request(body.question)
                else "Understanding the question and planning the evidence path"
            )
            session.add(
                RunEvent(
                    org_id=ctx.org_id,
                    run_id=run.id,
                    stage=StageName.REPORT.value,
                    event="ask_queued",
                    payload={"phase": "preparing", "label": queued_label},
                )
            )
            return {
                "id": ask_run_id,
                "public_id": ask_public_id,
                "status": "pending",
                "gated": False,
                "plan": plan.name,
            }
        for batch_id in body.import_batch_ids:
            batch = session.get(ImportBatchRow, batch_id)
            if batch is None or batch.org_id != ctx.org_id:
                raise HTTPException(404, f"import batch {batch_id} not found")
        parent_public_id: str | None = None
        if body.parent_run_id:
            parent = _owned_run(session, body.parent_run_id, ctx)
            parent_public_id = parent.public_id
        retrieval_limit = effective_works_cap(plan, body.retrieval_limit)
        paper_limit = min(
            body.paper_limit or body.screen_limit or retrieval_limit,
            retrieval_limit,
        )
        stored_paper_limit = paper_limit if body.paper_limit or body.screen_limit else 0
        run = Run(
            org_id=ctx.org_id,
            project_id=project.id if project else None,
            question=body.question,
            status="pending",
            config={
                "mode": "search",
                "model": chat_model.id,
                "language": ctx.language,
                "git_revision": git_revision,
                "query": body.query,
                "live": body.live,
                "pubmed": body.pubmed,
                "screen": body.screen,
                "review_method": body.review_method,
                "paper_limit": stored_paper_limit,
                "paper_limit_semantics": "final_eligible_output",
                "screen_limit": 0,
                "acquire": body.acquire,
                "full_text": body.full_text,
                "year_from": body.year_from,
                "year_to": body.year_to,
                "peer_reviewed_only": body.peer_reviewed_only,
                "web_search": body.web_search,
                "web_search_public_data_confirmed": body.web_search_public_data_confirmed,
                "snowball": body.snowball,
                "snowball_rounds": SNOWBALL_ROUNDS,
                "semantic": body.semantic,
                "retrieval_limit": retrieval_limit,
                "exhaustive": body.exhaustive,
                "canary_ids": body.canary_ids,
                "gate_protocol": body.gate_protocol,
                "import_batch_ids": body.import_batch_ids,
                "parent_run": parent_public_id,
            },
        )
        session.add(run)
        session.flush()
        try:
            cost_action = begin_ai_action(
                session,
                org,
                action="search",
                resource_type="run",
                resource_id=run.id,
                run_id=run.id,
            )
            configure_search_capacity(session, org, run, cost_action)
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        _attach_documents(session, ctx, run.id, body.document_ids)
        run_id = run.id
        run_public_id = run.public_id
        # Run, capacity reservation and durable queue row become visible
        # in one transaction, never as an orphaned pending run.
        enqueue_job(
            background,
            _execute,
            run_id,
            query=body.query,
            live=body.live,
            pubmed=body.pubmed,
            screen=body.screen,
            paper_limit=stored_paper_limit,
            screen_limit=0,
            acquire=body.acquire,
            full_text=body.full_text,
            year_from=body.year_from,
            year_to=body.year_to,
            peer_reviewed_only=body.peer_reviewed_only,
            web_search=body.web_search,
            snowball=body.snowball,
            semantic=body.semantic,
            retrieval_limit=retrieval_limit,
            exhaustive=body.exhaustive,
            canary_ids=body.canary_ids,
            gate_protocol=body.gate_protocol,
            import_batch_ids=body.import_batch_ids,
            model=chat_model.id,
            frozen_protocol=(frozen_protocol.model_dump(mode="json") if frozen_protocol else None),
            session=session,
            queue_org_id=ctx.org_id,
        )
        org_capacity_budget = capacity_budget_for_org(org, plan)
        return {
            "id": run_id,
            "public_id": run_public_id,
            "status": "pending",
            "gated": body.gate_protocol,
            "plan": plan.name,
            "capacity_reserved_percent": round(
                cost_action.reserved_credits / org_capacity_budget * 100, 1
            )
            if org_capacity_budget
            else None,
        }


def _public_run_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Expose only the user-authored and user-facing run configuration.

    An allowlist prevents newly introduced scheduler, metering, or tracing
    fields from silently becoming part of the tenant API contract. Model
    choices are user-facing state and remain visible to their conversation.
    """
    source = config or {}
    public_keys = (
        "mode",
        "language",
        "model",
        "chat_model",
        "query",
        "live",
        "pubmed",
        "screen",
        "review_method",
        "paper_limit",
        "paper_limit_semantics",
        "screen_limit",
        "acquire",
        "full_text",
        "year_from",
        "year_to",
        "peer_reviewed_only",
        "web_search",
        "retrieval_limit",
        "exhaustive",
        "canary_ids",
        "gate_protocol",
        "living",
        "snowball",
        "snowball_rounds",
        "semantic",
        "import_batch_ids",
        "parent_run",
        "quality_warnings",
    )
    return {key: source[key] for key in public_keys if key in source}


def _recover_pubmed_runtime_failure(
    session: Session,
    run_id: int,
    action_id: str,
) -> Run | None:
    """Fail a requested PubMed arm instead of silently changing its protocol."""

    run = _recover_failed_run(session, run_id, _PUBMED_RUNTIME_UNAVAILABLE_MESSAGE)
    if run is None:
        return None
    session.add(
        RunEvent(
            org_id=run.org_id,
            run_id=run.id,
            stage=StageName.RETRIEVAL.value,
            event="pubmed_search_blocked",
            payload={"reason": "deployment_feature_disabled"},
        )
    )
    if action_id:
        finish_ai_action(session, action_id, status="failed")
    return run


def _block_pubmed_resume(
    session: Session,
    run_id: int,
    *,
    resume_status: RunStatus,
) -> Run | None:
    """Return a resume to its retryable state when the PubMed gate changed."""

    run = session.scalar(
        select(Run)
        .where(Run.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None or is_terminal(run.status):
        return run
    if run.status == RunStatus.RUNNING.value:
        set_status(run, resume_status)
    elif run.status != resume_status.value:
        return run
    run.finished_at = None
    latest = session.scalar(
        select(RunEvent)
        .where(
            RunEvent.run_id == run.id,
            RunEvent.org_id == run.org_id,
            RunEvent.event == "pubmed_resume_blocked",
        )
        .order_by(RunEvent.id.desc())
        .limit(1)
    )
    if latest is None or (latest.payload or {}).get("resume_status") != resume_status.value:
        session.add(
            RunEvent(
                org_id=run.org_id,
                run_id=run.id,
                stage=StageName.RETRIEVAL.value,
                event="pubmed_resume_blocked",
                payload={
                    "reason": "deployment_feature_disabled",
                    "resumable": True,
                    "resume_status": resume_status.value,
                },
            )
        )
    return run


def _record_living_refresh_completion(session: Session, refresh_run: Run) -> None:
    """Advance a living monitor only after one child completed successfully."""

    if refresh_run.status != RunStatus.COMPLETED.value:
        return
    baseline_public_id = str((refresh_run.config or {}).get("living_refresh_baseline") or "")
    if not baseline_public_id:
        return
    baseline = session.scalar(
        select(Run)
        .where(
            Run.public_id == baseline_public_id,
            Run.org_id == refresh_run.org_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if baseline is None:
        return
    monitor = dict((baseline.config or {}).get("living_monitor") or {})
    completed_at = refresh_run.finished_at or datetime.now(UTC)
    completed_at = completed_at if completed_at.tzinfo else completed_at.replace(tzinfo=UTC)
    previous_raw = monitor.get("last_checked_at")
    previous_checked = datetime.fromisoformat(str(previous_raw)) if previous_raw else None
    if previous_checked is not None and previous_checked.tzinfo is None:
        previous_checked = previous_checked.replace(tzinfo=UTC)
    if monitor.get("active_refresh_run") == refresh_run.public_id:
        monitor.pop("active_refresh_run", None)
    # A delayed retry of an older child must not move the successful-check
    # cursor backwards after a newer refresh has already completed.
    if previous_checked is None or completed_at >= previous_checked:
        monitor.update(
            {
                "last_checked_at": completed_at.isoformat(),
                "last_refresh_run": refresh_run.public_id,
            }
        )
    baseline.config = {
        **dict(baseline.config or {}),
        "living_monitor": monitor,
    }
    refresh_config = dict(refresh_run.config or {})
    already_recorded = bool(refresh_config.get("living_refresh_completion_recorded_at"))
    if not already_recorded:
        session.add(
            RunEvent(
                org_id=baseline.org_id,
                run_id=baseline.id,
                stage="living",
                event="living_refresh_completed",
                payload={
                    "refresh_run": refresh_run.public_id,
                    "completed_at": completed_at.isoformat(),
                },
            )
        )
        refresh_run.config = {
            **refresh_config,
            "living_refresh_completion_recorded_at": completed_at.isoformat(),
        }


def _execute_extraction_batch(
    run_id: int,
    fields: list[str],
    action_id: str,
    work_ids: list[str] | None,
    capacity_costs: list[int] | None,
) -> None:
    """Background task: fill the evidence table for a run's included works,
    quote-verified against the stored full text where one was acquired."""
    settings = get_settings()
    store = LocalDocumentStore(settings.documents_dir)
    with db_session() as session:
        run = session.get(Run, run_id)
        if run is None:
            return
        org = session.get(Org, run.org_id)
        assert org is not None
        reservation_query = select(CapacityReservationRow).where(
            CapacityReservationRow.action_id == action_id,
            CapacityReservationRow.org_id == org.id,
            CapacityReservationRow.run_id == run.id,
            CapacityReservationRow.action == "extraction",
            CapacityReservationRow.resource_type == "run_extraction",
            CapacityReservationRow.resource_id == str(run.id),
        )
        reservation = session.scalar(reservation_query)
        if reservation is None or reservation.status != "active":
            return
        if capacity_costs is not None and (
            work_ids is None
            or len(work_ids) != len(set(work_ids))
            or len(capacity_costs) != len(work_ids) + 1
            or any(type(cost) is not int or cost < 0 for cost in capacity_costs)
            or (capacity_costs[0] != 0)
            or (capacity_costs[-1] != reservation.reserved_credits)
            or any(
                (
                    right < left
                    for left, right in zip(capacity_costs, capacity_costs[1:], strict=False)
                )
            )
        ):
            raise ValueError("invalid extraction capacity snapshot")
        if capacity_costs is None and reservation.reserved_credits:
            raise ValueError("reserved extraction requires its capacity snapshot")
        batch_ids = (
            work_ids
            if work_ids is not None
            else list(
                session.scalars(
                    select(ExtractionRow.work_id).where(
                        ExtractionRow.org_id == org.id,
                        ExtractionRow.run_id == run.id,
                        ExtractionRow.status == "pending",
                    )
                )
            )
        )
        rows_query = (
            select(ExtractionRow)
            .where(
                ExtractionRow.org_id == org.id,
                ExtractionRow.run_id == run.id,
                ExtractionRow.work_id.in_(batch_ids),
            )
            .order_by(ExtractionRow.id)
            .execution_options(populate_existing=True)
        )
        works = {
            w.id: w for w in works_for_run(session, run_id, included_only=False, org_id=run.org_id)
        }
        session.add(
            RunEvent(
                org_id=run.org_id,
                run_id=run_id,
                stage=StageName.REPORT.value,
                event="extraction_started",
                payload={
                    "works": len(batch_ids),
                    "fields": fields,
                    "action_id": action_id,
                },
            )
        )
        session.commit()
        pool = None
        while True:
            _capture_transaction_lock(session, org.id, f"extraction:{action_id}")
            reservation = session.scalar(
                reservation_query.execution_options(populate_existing=True)
            )
            if reservation is None or reservation.status != "active":
                return
            rows = session.scalars(rows_query).all()
            completed = sum(row.status == "done" for row in rows)
            row = next((item for item in rows if item.status == "pending"), None)
            if row is None:
                session.scalar(select(Org.id).where(Org.id == org.id).with_for_update())
                finish_ai_action(session, action_id)
                session.add(
                    RunEvent(
                        org_id=org.id,
                        run_id=run.id,
                        stage=StageName.REPORT.value,
                        event="extraction_done",
                        payload={
                            "works": completed,
                            "fields": fields,
                            "verified_cells": sum(
                                bool(cell.get("verified"))
                                for item in rows
                                if item.status == "done"
                                for cell in item.payload.values()
                            ),
                        },
                    )
                )
                return
            if pool is None:
                pool = _build_scoped_pool(
                    session,
                    org,
                    action_id=action_id,
                    resource_type="run_extraction",
                    resource_id=run.id,
                    run_id=run.id,
                    isolated_usage=session.get_bind().dialect.name == "postgresql",
                )
                if pool is None:
                    finish_ai_action(session, action_id, status="failed")
                    return
            pool.budget = action_budget(session, action_id)
            work = works.get(row.work_id)
            if work is None:
                row.status = "failed"
                session.commit()
                continue
            pages: list[str] = []
            doc = session.scalar(
                select(DocumentRow).where(
                    DocumentRow.run_id == run_id, DocumentRow.work_id == row.work_id
                )
            )
            if doc is not None and doc.checksum:
                content = store.get(doc.checksum)
                if content and content[:5] == b"%PDF-":
                    pages = extract_page_texts(content)
            try:
                payload, model_name = extract_for_work(pool, fields, work, pages)
            except BudgetExceededError:
                row.status = "pending"
                session.add(
                    RunEvent(
                        org_id=run.org_id,
                        run_id=run_id,
                        stage=StageName.REPORT.value,
                        event="extraction_paused",
                        payload={
                            "completed": completed,
                            "total": len(rows),
                            "reason": "protected AI budget reached",
                        },
                    )
                )
                session.scalar(select(Org.id).where(Org.id == org.id).with_for_update())
                finish_ai_action(session, action_id, status="paused")
                session.commit()
                return
            except Exception:
                logging.getLogger(__name__).exception(
                    "extraction for run %s work %s failed", run_id, row.work_id
                )
                row.status = "failed"
                session.commit()
                continue
            session.scalar(select(Org.id).where(Org.id == org.id).with_for_update())
            reservation = session.scalar(
                reservation_query.with_for_update().execution_options(populate_existing=True)
            )
            if reservation is None or reservation.status != "active":
                return
            if capacity_costs is not None:
                settled = reservation.reserved_credits - reservation.remaining_credits
                due = capacity_costs[completed + 1] - settled
                if due < 0 or due > reservation.remaining_credits:
                    raise ValueError("extraction settlement exceeds its capacity snapshot")
                consume_action_capacity(
                    session,
                    org,
                    action_id=action_id,
                    credits=due,
                    action="extraction",
                    run_id=run.id,
                    model=model_name,
                )
            row.payload = payload
            row.model = model_name
            row.status = "done"
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run_id,
                    stage=StageName.REPORT.value,
                    event="extraction_progress",
                    payload={
                        "completed": completed + 1,
                        "total": len(rows),
                        "work_id": row.work_id,
                        "verified_cells": sum(
                            bool(cell.get("verified"))
                            for item in rows
                            if item.status == "done"
                            for cell in item.payload.values()
                        ),
                    },
                )
            )
            session.commit()


def _load_import_batches(
    session: Session, org_id: int, batch_ids: list[int]
) -> tuple[list[WorkRecord], list[dict[str, Any]]]:
    """Materialize uploaded reference batches as WorkRecords for the pipeline."""
    records: list[WorkRecord] = []
    meta: list[dict[str, Any]] = []
    for batch_id in batch_ids:
        row = session.get(ImportBatchRow, batch_id)
        if row is None or row.org_id != org_id:
            continue
        label = row.label or row.filename
        for index, item in enumerate(row.records):
            records.append(
                WorkRecord(
                    id=f"import:{row.id}:{index}",
                    doi=item.get("doi") or None,
                    title=item.get("title") or "untitled record",
                    abstract=item.get("abstract") or None,
                    year=item.get("year"),
                    venue=item.get("venue") or None,
                    authors=list(item.get("authors") or []),
                    source=f"import:{label}",
                )
            )
        meta.append({"label": label, "filename": row.filename, "count": row.count})
    return (records, meta)

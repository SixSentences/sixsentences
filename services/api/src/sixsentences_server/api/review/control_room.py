"""Review service: control room routes (1 operation under /runs)."""

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.helpers import _public_event_payload
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.runs import _final_decisions, _owned_run
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    BackgroundJobRow,
    DocumentRow,
    ExtractionRow,
    RunEvent,
    ScreeningDecisionRow,
    SourceRecordRow,
    db_session,
)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the control room routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/runs/{run_id}/control-room")
    def get_control_room(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """Live operational view reconstructed from durable run ledgers."""
        stage_definitions = [
            ("protocol_synthesis", "Protocol", "Freeze the review contract"),
            ("query_compilation", "Query", "Compile and pressure-test the strategy"),
            ("retrieval", "Retrieval", "Collect and deduplicate candidate records"),
            ("integrity", "Integrity", "Check provenance, retractions and anomalies"),
            ("ranking", "Ranking", "Order records by relevance and evidence signals"),
            (
                "screening_title_abstract",
                "Title & abstract",
                "Apply eligibility criteria to every candidate",
            ),
            ("snowball", "Snowballing", "Follow references and citing works"),
            ("acquisition", "Full texts", "Retrieve and parse eligible reports"),
            (
                "screening_full_text",
                "Deep screen",
                "Confirm eligibility against the complete report",
            ),
            ("web_search", "Web sources", "Collect relevant grey literature"),
            ("report", "Record", "Assemble the auditable review record"),
        ]
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            config = dict(run.config or {})
            expected = [
                stage
                for stage, _, _ in stage_definitions
                if not (
                    stage == "screening_title_abstract"
                    and (not config.get("screen"))
                    or (
                        stage == "snowball"
                        and (not (config.get("snowball") and config.get("screen")))
                    )
                    or (
                        stage == "acquisition"
                        and (not (config.get("acquire") or config.get("full_text")))
                    )
                    or (stage == "screening_full_text" and (not config.get("full_text")))
                    or (stage == "web_search" and (not config.get("web_search")))
                )
            ]
            events = session.scalars(
                select(RunEvent)
                .where(RunEvent.run_id == run.id, RunEvent.org_id == ctx.org_id)
                .order_by(RunEvent.id)
            ).all()
            by_stage: dict[str, list[RunEvent]] = {}
            for event in events:
                by_stage.setdefault(event.stage, []).append(event)
            source_rows = session.scalars(
                select(SourceRecordRow).where(
                    SourceRecordRow.run_id == run.id,
                    SourceRecordRow.org_id == ctx.org_id,
                )
            ).all()
            source_count = len({row.work_id for row in source_rows})
            citation_ids = {row.work_id for row in source_rows if row.source == "citation-snowball"}
            decisions = session.scalars(
                select(ScreeningDecisionRow)
                .where(
                    ScreeningDecisionRow.run_id == run.id,
                    ScreeningDecisionRow.org_id == ctx.org_id,
                )
                .order_by(ScreeningDecisionRow.id)
            ).all()
            final = _final_decisions(session, run.id, ctx.org_id)
            final_counts = {
                verdict: sum(row.verdict == verdict for row in final.values())
                for verdict in ("include", "unsure", "exclude")
            }
            included_ids = {work_id for work_id, row in final.items() if row.verdict == "include"}
            documents = session.scalars(
                select(DocumentRow).where(
                    DocumentRow.run_id == run.id, DocumentRow.org_id == ctx.org_id
                )
            ).all()
            extractions = session.scalars(
                select(ExtractionRow).where(
                    ExtractionRow.run_id == run.id, ExtractionRow.org_id == ctx.org_id
                )
            ).all()
            retrieved_full_texts = sum(row.status == "retrieved" for row in documents)
            for event in by_stage.get("acquisition") or []:
                if event.event not in {"acquisition_progress", "acquisition_done"}:
                    continue
                try:
                    retrieved_full_texts = max(
                        retrieved_full_texts,
                        int((event.payload or {}).get("retrieved") or 0),
                    )
                except (TypeError, ValueError):
                    continue
            recent_jobs = session.scalars(
                select(BackgroundJobRow).order_by(BackgroundJobRow.id.desc()).limit(200)
            ).all()
            jobs = [job for job in recent_jobs if job.args and str(job.args[0]) == str(run.id)]
            active_job = jobs[0] if jobs else None
            worker_notice = ""
            if (
                active_job is not None
                and active_job.status == "queued"
                and (active_job.attempts > 0)
            ):
                worker_notice = (
                    "A previous attempt was interrupted. The run will retry automatically."
                )
            elif active_job is not None and active_job.status == "failed":
                worker_notice = "The background job could not finish after several attempts. Retry the run or contact support."

            def latest_stage_payload(stage: str, *event_names: str) -> dict[str, Any]:
                for event in reversed(by_stage.get(stage) or []):
                    if not event_names or event.event in event_names:
                        return dict(event.payload or {})
                return {}

            base_screen_payload = latest_stage_payload(
                "screening_title_abstract", "screening_progress", "screening_started"
            )
            base_screen_done = len(
                {
                    row.work_id
                    for row in decisions
                    if not row.reviewer.startswith("fulltext:") and row.work_id not in citation_ids
                }
            )
            base_screen_total = int(base_screen_payload.get("total") or 0)
            if base_screen_total <= 0:
                base_screen_total = max(1, source_count)
            snowball_payload = latest_stage_payload(
                "snowball", "snowball_screening_progress", "snowball_screening_started"
            )
            snowball_done = int(snowball_payload.get("completed") or 0)
            snowball_total = int(
                snowball_payload.get("total")
                or snowball_payload.get("candidates")
                or len(citation_ids)
            )
            acquisition_payload = latest_stage_payload(
                "acquisition", "acquisition_progress", "acquisition_done"
            )
            acquisition_done = int(acquisition_payload.get("completed") or 0)
            acquisition_total = int(
                acquisition_payload.get("total")
                or acquisition_payload.get("sought")
                or len(included_ids)
            )
            fulltext_payload = latest_stage_payload(
                "screening_full_text",
                "fulltext_screening_progress",
                "fulltext_screening_started",
                "fulltext_screening_done",
            )
            fulltext_done = int(
                fulltext_payload.get("completed") or fulltext_payload.get("assessed") or 0
            )
            fulltext_total = int(
                fulltext_payload.get("total")
                or fulltext_payload.get("assessed")
                or retrieved_full_texts
            )
            stage_progress: dict[str, tuple[int, int]] = {
                "protocol_synthesis": (
                    int(bool(by_stage.get("protocol_synthesis"))),
                    1,
                ),
                "query_compilation": (int(bool(by_stage.get("query_compilation"))), 1),
                "retrieval": (source_count, max(source_count, 1)),
                "integrity": (int(bool(by_stage.get("integrity"))), 1),
                "ranking": (int(bool(by_stage.get("ranking"))), 1),
                "screening_title_abstract": (
                    base_screen_done,
                    max(1, base_screen_total),
                ),
                "snowball": (snowball_done, max(1, snowball_total)),
                "acquisition": (acquisition_done, max(1, acquisition_total)),
                "screening_full_text": (fulltext_done, max(1, fulltext_total)),
                "web_search": (int(bool(by_stage.get("web_search"))), 1),
                "report": (int(run.prisma is not None), 1),
            }
            now = datetime.now(UTC)

            def aware(value: datetime) -> datetime:
                return value if value.tzinfo else value.replace(tzinfo=UTC)

            terminal_events: dict[str, set[str]] = {
                "protocol_synthesis": {
                    "protocol_approved" if config.get("gate_protocol") else "protocol_created"
                },
                "query_compilation": {"queries_compiled"},
                "retrieval": {"dedup_done"},
                "integrity": {"integrity_signals_done", "peer_review_filter"},
                "ranking": {"ranking_done"},
                "screening_title_abstract": {"screening_done"},
                "acquisition": {"acquisition_done", "acquisition_skipped"},
                "screening_full_text": {"fulltext_screening_done"},
                "web_search": {
                    "web_search_done",
                    "web_search_partial",
                    "web_search_failed",
                    "web_search_skipped",
                },
                "report": {"run_completed"},
            }
            failed_stages = {
                "web_search"
                for event in by_stage.get("web_search", [])
                if event.event == "web_search_failed"
            }

            def stage_has_terminal_event(stage: str) -> bool:
                stage_events = by_stage.get(stage) or []
                if stage == "snowball":
                    rounds = [
                        event for event in stage_events if event.event == "snowball_round_done"
                    ]
                    if not rounds:
                        return False
                    target_rounds = max(1, int(config.get("snowball_rounds") or 1))
                    latest_round = max(
                        int((event.payload or {}).get("round") or 0) for event in rounds
                    )
                    saturated = any(
                        int((event.payload or {}).get("new_records") or 0) == 0 for event in rounds
                    )
                    return saturated or latest_round >= target_rounds
                wanted = terminal_events.get(stage, set())
                return any(event.event in wanted for event in stage_events)

            started = {stage for stage in expected if by_stage.get(stage)}
            completed: set[str] = set()
            if run.status == "completed":
                completed.update(stage for stage in expected if stage not in failed_stages)
            else:
                for stage in expected:
                    if stage_has_terminal_event(stage):
                        completed.add(stage)
            current_stage = None
            if run.status in {
                "pending",
                "running",
                "paused",
                "awaiting_protocol_approval",
            }:
                current_stage = next((stage for stage in expected if stage not in completed), None)
            elif run.status == "failed":
                incomplete_started = [
                    stage for stage in expected if stage in started and stage not in completed
                ]
                if incomplete_started:
                    current_stage = max(
                        incomplete_started,
                        key=lambda stage: (by_stage.get(stage) or [])[-1].id,
                    )
            stage_payload: list[dict[str, Any]] = []
            fractions: list[float] = []
            for stage, label, description in stage_definitions:
                if stage not in expected:
                    continue
                stage_events = by_stage.get(stage) or []
                done, total = stage_progress[stage]
                progress = (
                    1.0
                    if stage in completed
                    else min(1.0, done / max(total, 1))
                    if stage == current_stage
                    else 0.0
                )
                status = (
                    "failed"
                    if stage in failed_stages
                    else "completed"
                    if stage in completed
                    else "failed"
                    if stage == current_stage and run.status == "failed"
                    else "active"
                    if stage == current_stage and run.status in {"pending", "running"}
                    else "paused"
                    if stage == current_stage
                    and run.status in {"paused", "awaiting_protocol_approval"}
                    else "waiting"
                )
                started_at = stage_events[0].created_at if stage_events else None
                finished_at = None
                if status == "completed" and stage_events:
                    wanted = terminal_events.get(stage, set())
                    terminal = next(
                        (
                            event
                            for event in reversed(stage_events)
                            if event.event in wanted
                            or (stage == "snowball" and event.event == "snowball_round_done")
                        ),
                        None,
                    )
                    finished_at = (
                        terminal.created_at
                        if terminal is not None
                        else (run.finished_at if stage == expected[-1] else None)
                        or stage_events[-1].created_at
                    )
                end_time = finished_at if status == "completed" and finished_at is not None else now
                duration_seconds = (
                    max(0, int((aware(end_time) - aware(started_at)).total_seconds()))
                    if started_at
                    else None
                )
                fractions.append(progress)
                stage_payload.append(
                    {
                        "id": stage,
                        "label": label,
                        "description": description,
                        "status": status,
                        "progress": round(progress, 4),
                        "completed_units": done,
                        "total_units": total,
                        "duration_seconds": duration_seconds,
                        "event_count": len(stage_events),
                    }
                )
            overall = sum(fractions) / max(1, len(fractions))
            elapsed_seconds = max(1, int((now - aware(run.created_at)).total_seconds()))
            recent_cutoff = now - timedelta(minutes=10)
            recent_decisions = [row for row in decisions if aware(row.created_at) >= recent_cutoff]
            recent_window_seconds = (
                max(
                    60,
                    int(
                        (
                            now
                            - aware(
                                recent_decisions[0].created_at
                                if recent_decisions
                                else run.created_at
                            )
                        ).total_seconds()
                    ),
                )
                if decisions
                else 60
            )
            throughput = round(len(recent_decisions) / recent_window_seconds * 60, 1)
            eta_seconds: int | None = None
            eta_scope = "complete" if run.status == "completed" else "unknown"
            eta_basis = ""
            eta_open_ended = False
            if current_stage and run.status in {"pending", "running"}:
                done, total = stage_progress[current_stage]
                rate_per_second = 0.0
                progress_event_name = {
                    "screening_title_abstract": "screening_progress",
                    "snowball": "snowball_screening_progress",
                    "acquisition": "acquisition_progress",
                    "screening_full_text": "fulltext_screening_progress",
                }.get(current_stage)
                progress_events = [
                    event
                    for event in by_stage.get(current_stage) or []
                    if progress_event_name and event.event == progress_event_name
                ]
                if current_stage == "snowball" and progress_events:
                    latest_round = int((progress_events[-1].payload or {}).get("round") or 0)
                    progress_events = [
                        event
                        for event in progress_events
                        if int((event.payload or {}).get("round") or 0) == latest_round
                    ]
                points = [
                    (
                        int((event.payload or {}).get("completed") or 0),
                        aware(event.created_at),
                    )
                    for event in progress_events[-10:]
                ]
                if len(points) >= 2:
                    units = points[-1][0] - points[0][0]
                    seconds = (points[-1][1] - points[0][1]).total_seconds()
                    if units > 0 and seconds > 0:
                        rate_per_second = units / seconds
                if rate_per_second <= 0 and done > 0:
                    active_stage = next(
                        (item for item in stage_payload if item["id"] == current_stage),
                        None,
                    )
                    active_seconds = (
                        int(active_stage.get("duration_seconds") or 0)
                        if active_stage is not None
                        else 0
                    )
                    if active_seconds > 0:
                        rate_per_second = done / active_seconds
                if rate_per_second > 0 and total > done:
                    eta_seconds = max(1, math.ceil((total - done) / rate_per_second))
                    eta_scope = "stage"
                    eta_basis = f"{rate_per_second * 60:.1f} records/min"
                    current_index = expected.index(current_stage)
                    eta_open_ended = any(
                        stage not in completed for stage in expected[current_index + 1 :]
                    )
            last_event = events[-1] if events else None
            return {
                "run_id": run.id,
                "status": run.status,
                "current_stage": current_stage,
                "overall_progress": round(overall, 4),
                "elapsed_seconds": elapsed_seconds,
                "eta_seconds": eta_seconds,
                "eta_scope": eta_scope,
                "eta_basis": eta_basis,
                "eta_open_ended": eta_open_ended,
                "throughput_per_minute": throughput,
                "stages": stage_payload,
                "decisions": {
                    **final_counts,
                    "total": len(final),
                    "pending": max(0, source_count - len(final)),
                },
                "records": {
                    "identified": source_count,
                    "snowball_candidates": len(citation_ids),
                    "full_texts_retrieved": retrieved_full_texts,
                    "extractions_completed": sum(row.status == "done" for row in extractions),
                },
                "worker": {
                    "status": active_job.status if active_job else "inline",
                    "attempt": active_job.attempts if active_job else 0,
                    "max_attempts": active_job.max_attempts if active_job else 0,
                    "last_error": worker_notice,
                },
                "activity": [
                    {
                        "id": event.id,
                        "stage": event.stage,
                        "event": event.event,
                        "payload": _public_event_payload(event.payload),
                        "created_at": event.created_at.isoformat(),
                    }
                    for event in events[-40:][::-1]
                ],
                "active_event": {
                    "stage": last_event.stage,
                    "event": last_event.event,
                    "payload": _public_event_payload(last_event.payload),
                }
                if last_event
                else None,
            }

    return router

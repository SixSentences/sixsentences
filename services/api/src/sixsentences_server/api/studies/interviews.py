"""Studies service: interviews routes (15 operations under /interviews)."""

import base64
import binascii
import logging
import re
import secrets
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from sixsentences_server.agent.actions import bind_workspace_actions
from sixsentences_server.agent.events import current_agent_cancel_check, emit_agent_event
from sixsentences_server.agent.ledger import (
    agent_turn_action_id,
    current_agent_turn_row_id,
    fence_agent_turn,
)
from sixsentences_server.agent.runtime import (
    review_execution_results,
    transcript_execution_fallback,
)
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.agent_turns import (
    SpecialistTurnRequest,
    _begin_specialist_chat_start,
    _ensure_specialist_user_message,
    _is_specialist_terminal_receipt,
    _lock_specialist_chat_resource,
    _persist_specialist_terminal_receipts_for_history,
    _reset_specialist_chat,
    _specialist_chat_sse,
    _specialist_chat_sync,
    _specialist_history_message_visible,
    _specialist_message_belongs_to_turn,
)
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.documents import _remove_tree_missing_ok
from sixsentences_server.api.shared.entitlements import (
    _finish_resource_actions,
    _http_402,
    _require_storage,
)
from sixsentences_server.api.shared.http import _last_sse_event_id
from sixsentences_server.api.shared.models import _resolve_chat_model_for, _scoped_action_pool
from sixsentences_server.api.shared.projects import _owned_project, _project_event
from sixsentences_server.api.shared.studies import _interview_segment_dicts, _owned_interview
from sixsentences_server.api.studies.helpers import (
    _interview_audio_path,
    _interview_dir,
    _voice_interview_analysis_scope_ready,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.context_history import load_context_rows
from sixsentences_server.core.db import (
    InterviewMessageRow,
    InterviewRow,
    InterviewSegmentRow,
    Org,
    VoiceSessionRow,
    WriterInterviewContextRow,
    db_session,
    new_capability_token,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    begin_ai_action,
    charge_credits,
    check_can_ask,
    check_credits,
    check_interview_upload,
    interview_analysis_cost,
    interview_minutes_cost,
    plan_for_org,
    question_cost,
)
from sixsentences_server.core.locale import infer_response_language
from sixsentences_server.core.media_provenance import (
    audio_provenance_sidecar,
    interview_provenance,
    provenance_text,
)
from sixsentences_server.interviews.analysis import run_interview_agent
from sixsentences_server.interviews.audio import (
    ACCEPTED_SUFFIXES,
    AudioProcessingError,
    probe_duration_ms,
)
from sixsentences_server.interviews.report import render_report_tex
from sixsentences_server.interviews.service import (
    format_timestamp,
    interview_pipeline,
    resolve_transcribe_model,
    transcribe_model_ids,
)
from sixsentences_server.jobs import enqueue_job
from sixsentences_server.llm.base import LLMCancelledError, LLMConfigError
from sixsentences_server.llm.models import ai_unavailable_message
from sixsentences_server.writer.service import compile_document


class InterviewCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=300)
    content_base64: str = Field(min_length=1, max_length=140000000)
    title: str = Field(default="", max_length=240)
    language: str = Field(default="auto", pattern="^(auto|en|de)$")
    guide: str = Field(default="", max_length=8000)
    model: str = Field(default="auto", max_length=40)
    project_id: int | None = None


class InterviewPatch(BaseModel):
    title: str | None = Field(default=None, max_length=240)
    guide: str | None = Field(default=None, max_length=8000)
    speakers: dict[str, str] | None = None
    project_id: int | None = None


class InterviewSegmentPatch(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class InterviewAnalyzeCreate(BaseModel):
    model: str = Field(default="auto", max_length=60)


class InterviewChatCreate(SpecialistTurnRequest):
    question: str = Field(min_length=2, max_length=4000)
    model: str = Field(default="auto", max_length=60)


_VOICE_SESSION_AGGREGATE_RECEIPT_FIELDS = frozenset(
    {
        "version",
        "observed_cost_usd",
        "accounted_cost_usd",
        "reserved_cost_usd",
        "input_audio_ms",
        "turns_started",
        "provider_connections",
        "customer_observed_cost_usd",
        "customer_cost_fallback_used",
        "duration_ms",
        "meter_complete",
        "customer_meter_policy",
        "customer_cost_usd",
        "operator_uncertain_cost_usd",
    }
)


def _minimize_deleted_interview_voice_session(row: VoiceSessionRow) -> None:
    """Remove participant content while preserving bounded usage accounting."""
    row.public_id = new_capability_token()
    row.interview_id = None
    row.participant_label = ""
    row.prompt = ""
    row.relay_ticket_hash = ""
    row.relay_ticket_expires_at = None
    row.relay_state = {
        key: value
        for key, value in dict(row.relay_state or {}).items()
        if key in _VOICE_SESSION_AGGREGATE_RECEIPT_FIELDS
    }
    row.error = ""
    row.consent_at = None
    row.consent_fingerprint = ""
    row.consent_snapshot = {}


def _expire_stalled_interview(row: InterviewRow) -> None:
    """Turn an orphaned in-process transcription into a retryable state."""
    if row.status != "pending":
        return
    created_at = row.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    grace_minutes = min(90, 10 + row.duration_ms // 120000)
    if datetime.now(UTC) - created_at < timedelta(minutes=grace_minutes):
        return
    row.status = "error"
    row.error = "Transcription was interrupted or timed out. Upload the recording again."


def _bump_interview_revision(row: InterviewRow) -> None:
    config = dict(row.config or {})
    config["revision"] = int(config.get("revision", 1)) + 1
    row.config = config


def _interview_json(
    row: InterviewRow, *, segments: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    config = dict(row.config or {})
    payload: dict[str, Any] = {
        "id": row.public_id,
        "project_id": row.project_id,
        "title": row.title,
        "kind": row.kind,
        "status": row.status,
        "error": row.error,
        "language": row.language,
        "guide": row.guide,
        "duration_ms": row.duration_ms,
        "byte_size": row.byte_size,
        "audio_available": not row.audio_removed and row.byte_size > 0,
        "speakers": dict(row.speakers or {}),
        "analysis": dict(row.analysis or {}),
        "source_integrity": config.get("source_integrity"),
        "pipeline": config.get("pipeline", []),
        "active_stage": config.get("active_stage", ""),
        "analyzing": bool(config.get("analyzing")),
        "segment_count": int(config.get("segment_count", 0)),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }
    if segments is not None:
        payload["segments"] = segments
    return payload


def interview_chat(
    interview_id: str,
    body: InterviewChatCreate,
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """Grounded conversation about one interview. Every factual claim is
    backed by quotes verified verbatim against the stored transcript."""
    if current_agent_turn_row_id() is None:
        return _specialist_chat_sync(
            kind="interview",
            resource_id=interview_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            worker=lambda: interview_chat(interview_id, body, ctx),
            authorize=lambda session: _owned_interview(session, interview_id, ctx),
        )
    with db_session() as session:
        _begin_specialist_chat_start(session)
        chat_model = _resolve_chat_model_for(session, ctx, body.model)
        row = _owned_interview(session, interview_id, ctx)
        _lock_specialist_chat_resource(session, row)
        if row.status != "ready":
            raise HTTPException(409, "the transcript is not ready yet")
        voice_scoped = bool((row.config or {}).get("study_id"))
        if voice_scoped and (
            not _voice_interview_analysis_scope_ready(session, row, for_update=True)
        ):
            raise HTTPException(
                409,
                {
                    "code": "interview_processing_scope_required",
                    "message": "Review and reapprove the exact interview-study scope before sending this transcript to an AI provider.",
                },
            )
        org = session.get(Org, ctx.org_id)
        assert org is not None
        try:
            plan = check_can_ask(
                session,
                org,
                multiplier=chat_model.multiplier,
                input_chars=len(body.question),
                context_size=None,
            )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        interview_base_credits = question_cost(
            chat_model.multiplier,
            plan=plan,
            input_chars=len(body.question),
            context_size=None,
        )
        history = load_context_rows(
            session,
            InterviewMessageRow,
            resource_column=InterviewMessageRow.interview_id,
            resource_id=row.id,
            org_id=row.org_id,
            current_request=body.question,
        )
        transcript_revision = int((row.config or {}).get("revision", 1))
        transcript_segments = _interview_segment_dicts(session, row.id)
        transcript_speakers = dict(row.speakers or {})
        transcript_title = row.title
        transcript_analysis = dict(row.analysis or {})
        response_language = infer_response_language(body.question, ctx.language)
        cancel_check = current_agent_cancel_check()

        def raise_if_cancelled() -> None:
            if cancel_check is not None and cancel_check():
                raise LLMCancelledError("interview agent turn cancelled")

        def require_same_transcript_revision() -> None:
            session.refresh(row)
            current_revision = int((row.config or {}).get("revision", 1))
            if current_revision != transcript_revision:
                raise HTTPException(
                    409,
                    "the transcript changed while this answer was being prepared; run the request again against the current revision",
                )

        try:
            with _scoped_action_pool(
                session,
                org,
                action="interview_chat",
                resource_type="interview",
                resource_id=row.id,
                model_id=chat_model.id,
                action_id=agent_turn_action_id(ctx.org_id, body.turn_id),
                reserve_credits=interview_base_credits,
                settle_reserved_credits=False,
            ) as pool:
                _fence_interview_chat_provider_egress(
                    session,
                    interview_id=row.id,
                    transcript_revision=transcript_revision,
                    voice_scoped=voice_scoped,
                )
                turn = run_interview_agent(
                    pool,
                    request=body.question,
                    segments=transcript_segments,
                    speakers=transcript_speakers,
                    title=transcript_title,
                    analysis=transcript_analysis,
                    history=[
                        {"role": message.role, "content": message.content}
                        for message in reversed(history)
                        if not _is_specialist_terminal_receipt(message)
                        and (not _specialist_message_belongs_to_turn(message, body.turn_id))
                    ],
                    language=response_language,
                    assistant_preferences=ctx.assistant_preferences,
                )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        except LLMConfigError as exc:
            raise HTTPException(503, ai_unavailable_message()) from exc
        raise_if_cancelled()
        require_same_transcript_revision()
        answer = turn.answer
        execution_results = [
            {
                "operation": "answer_from_transcript",
                "applied": False,
                "read_only": True,
                "status": turn.outcome,
                "transcript_revision": transcript_revision,
                "transcript_segments": len(transcript_segments),
                "verified_quote_count": len(turn.quotes),
                "verified_quotes": [
                    {
                        "segment": quote.get("segment"),
                        "speaker": quote.get("speaker"),
                        "timestamp": quote.get("timestamp"),
                        "text": quote.get("text"),
                        "verified": quote.get("verified") is True,
                    }
                    for quote in turn.quotes
                ],
            }
        ]
        try:
            with _scoped_action_pool(
                session,
                org,
                action="interview_chat_result_review",
                resource_type="interview",
                resource_id=row.id,
                model_id=chat_model.id,
                action_id=agent_turn_action_id(ctx.org_id, body.turn_id, "result_review"),
            ) as result_pool:
                _fence_interview_chat_provider_egress(
                    session,
                    interview_id=row.id,
                    transcript_revision=transcript_revision,
                    voice_scoped=voice_scoped,
                )
                reviewed = review_execution_results(
                    result_pool,
                    workspace="interview",
                    request=body.question,
                    initial_answer=answer,
                    executed_results=execution_results,
                    language=response_language,
                )
            answer = reviewed.answer
        except (EntitlementError, LLMConfigError):
            reviewed = transcript_execution_fallback(execution_results, language=response_language)
            answer = reviewed.answer
            emit_agent_event(
                "checkpoint.completed",
                tool="interview.inspect_results",
                label="Keep the verified transcript evidence"
                if reviewed.complete
                else "Transcript result needs attention",
                detail=reviewed.summary,
                output={
                    "status": "complete" if reviewed.complete else "needs_attention",
                    "result_count": len(execution_results),
                },
                result_count=len(turn.quotes),
            )
        raise_if_cancelled()
        require_same_transcript_revision()
        assistant_message = InterviewMessageRow(
            org_id=ctx.org_id,
            interview_id=row.id,
            role="assistant",
            content=answer,
            payload={
                "quotes": turn.quotes,
                "transcript_revision": transcript_revision,
                "workspace_actions": bind_workspace_actions(
                    turn.workspace_actions,
                    project_id=row.project_id,
                    source_type="interview",
                    source_id=row.public_id,
                    source_title=row.title,
                    source_numeric_id=row.id,
                ),
            },
        )
        raise_if_cancelled()
        fence_agent_turn(session)
        _ensure_specialist_user_message(
            session,
            kind="interview",
            resource_id=row.public_id,
            org_id=ctx.org_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
        )
        session.add(assistant_message)
        charge_credits(
            session,
            org,
            action="question",
            credits=interview_base_credits,
            model=chat_model.id,
        )
        raise_if_cancelled()
        require_same_transcript_revision()
        session.flush()
        return {
            "message_id": assistant_message.id,
            "answer": answer,
            "quotes": turn.quotes,
            "transcript_revision": transcript_revision,
            "workspace_actions": bind_workspace_actions(
                turn.workspace_actions,
                project_id=row.project_id,
                source_type="interview",
                source_id=row.public_id,
                source_title=row.title,
                source_numeric_id=row.id,
            ),
        }


def _fence_interview_chat_provider_egress(
    session: Session, *, interview_id: int, transcript_revision: int, voice_scoped: bool
) -> InterviewRow:
    """Authorize one interview-chat egress under the durable scope locks.

    Voice-derived transcripts are bound to the exact controller-approved
    study scope captured when the session was created. The study editor uses
    the same row lock, so keeping this transaction open across the provider
    call makes approval revocation linearizable with egress. SQLite has no
    row-level ``FOR UPDATE`` and therefore needs its database-wide writer
    fence for the comparatively rare voice-derived chat path.
    """
    if voice_scoped and session.get_bind().dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    interview = session.scalar(
        select(InterviewRow)
        .where(InterviewRow.id == interview_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if interview is None:
        raise HTTPException(404, "interview not found")
    config = dict(interview.config or {})
    if int(config.get("revision", 1)) != transcript_revision:
        raise HTTPException(
            409,
            "the transcript changed while this answer was being prepared; run the request again against the current revision",
        )
    current_voice_scoped = bool(config.get("study_id"))
    if current_voice_scoped != voice_scoped or (
        voice_scoped
        and (not _voice_interview_analysis_scope_ready(session, interview, for_update=True))
    ):
        raise HTTPException(
            409,
            {
                "code": "interview_processing_scope_required",
                "message": "Review and reapprove the exact interview-study scope before sending this transcript to an AI provider.",
            },
        )
    fence_agent_turn(session)
    return interview


def build_router(ctx: AppContext) -> APIRouter:
    """Register the interviews routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/interviews", status_code=202)
    def create_interview(
        body: InterviewCreate,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Upload one interview recording. The audio is normalized, chunk-
        transcribed with speaker turns and analyzed in the background; poll
        the interview for ready/error and the live pipeline stages."""
        from sixsentences_server.api.studies.jobs import _execute_interview

        settings = get_settings()
        provider = "google" if settings.gemini_enabled else ""
        if not provider:
            raise HTTPException(
                409,
                "Interview transcription is temporarily unavailable in this workspace. Please contact support.",
            )
        if body.model not in transcribe_model_ids():
            raise HTTPException(422, "unknown transcription model")
        suffix = Path(body.filename).suffix.lower()
        if suffix and suffix not in ACCEPTED_SUFFIXES:
            raise HTTPException(
                422,
                "Unsupported recording format. Upload MP3, M4A, WAV, OGG, FLAC or a common video container (MP4, MOV, WEBM).",
            )
        try:
            blob = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "invalid base64 payload") from exc
        if len(blob) > 100000000:
            raise HTTPException(422, "recordings are limited to 100 MB")
        with db_session() as entitlement_session:
            org = entitlement_session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_interview_upload(org, byte_size=len(blob), duration_ms=0)
            except EntitlementError as exc:
                raise _http_402(exc) from exc
        incoming = (
            settings.data_dir
            / "interviews"
            / "incoming"
            / f"{secrets.token_hex(8)}{suffix or '.bin'}"
        )
        incoming.parent.mkdir(parents=True, exist_ok=True)
        incoming.write_bytes(blob)
        try:
            duration_ms = probe_duration_ms(incoming, command=settings.ffprobe_cmd)
        except AudioProcessingError as exc:
            incoming.unlink(missing_ok=True)
            raise HTTPException(422, str(exc)) from exc
        resolved_model = resolve_transcribe_model(body.model, provider)
        fallback = Path(body.filename).stem.replace("-", " ").replace("_", " ").strip()
        try:
            with db_session() as session:
                org = session.get(Org, ctx.org_id)
                assert org is not None
                try:
                    plan = plan_for_org(org)
                    check_interview_upload(org, byte_size=len(blob), duration_ms=duration_ms)
                    check_credits(session, org, interview_minutes_cost(duration_ms, plan))
                    reserve = max(len(blob), (duration_ms // 60000 + 1) * 400000)
                    _require_storage(session, ctx, reserve)
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
                project = (
                    _owned_project(session, body.project_id, ctx)
                    if body.project_id is not None
                    else None
                )
                row = InterviewRow(
                    org_id=ctx.org_id,
                    project_id=body.project_id,
                    title=body.title.strip() or fallback or "Interview",
                    language=body.language,
                    model=resolved_model,
                    guide=body.guide.strip(),
                    duration_ms=duration_ms,
                    byte_size=len(blob),
                    config={
                        "pipeline": interview_pipeline(),
                        "active_stage": "",
                        "revision": 1,
                        "picker_model": body.model,
                        "ui_language": ctx.language,
                    },
                )
                session.add(row)
                session.flush()
                try:
                    cost_action = begin_ai_action(
                        session,
                        org,
                        action="interview",
                        resource_type="interview",
                        resource_id=row.id,
                    )
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
                row.config = {
                    **dict(row.config or {}),
                    "cost_action_id": cost_action.action_id,
                }
                if project is not None:
                    _project_event(
                        session,
                        project,
                        ctx,
                        "interview_added",
                        {"interview_id": row.id},
                    )
                resolved_id = row.id
                payload = _interview_json(row)
        except HTTPException:
            incoming.unlink(missing_ok=True)
            raise
        target = _interview_dir(resolved_id) / f"source{suffix or '.bin'}"
        shutil.move(str(incoming), str(target))
        enqueue_job(background, _execute_interview, resolved_id, queue_org_id=ctx.org_id)
        return payload

    @router.get("/interviews")
    def list_interviews(
        limit: int = 200, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            rows = session.scalars(
                select(InterviewRow)
                .where(InterviewRow.org_id == ctx.org_id)
                .order_by(InterviewRow.id.desc())
                .limit(max(1, min(limit, 500)))
            ).all()
            for row in rows:
                _expire_stalled_interview(row)
            return [_interview_json(row) for row in rows]

    @router.get("/interviews/{interview_id}")
    def get_interview(
        interview_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            _expire_stalled_interview(row)
            return _interview_json(row, segments=_interview_segment_dicts(session, row.id))

    @router.patch("/interviews/{interview_id}")
    def patch_interview(
        interview_id: str,
        body: InterviewPatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Rename the interview, adjust its guide, name the speakers, or
        move it between projects."""
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            if body.title is not None and body.title.strip():
                row.title = body.title.strip()
            if body.guide is not None:
                row.guide = body.guide.strip()
            if body.speakers is not None:
                current = dict(row.speakers or {})
                for label, name in body.speakers.items():
                    if label in current:
                        current[label] = str(name).strip()[:80] or label
                row.speakers = current
            if "project_id" in body.model_fields_set:
                if body.project_id is not None:
                    project = _owned_project(session, body.project_id, ctx)
                    _project_event(
                        session,
                        project,
                        ctx,
                        "interview_added",
                        {"interview_id": row.id},
                    )
                row.project_id = body.project_id
            _bump_interview_revision(row)
            session.flush()
            return _interview_json(row, segments=_interview_segment_dicts(session, row.id))

    @router.patch("/interviews/{interview_id}/segments/{segment_idx}")
    def patch_interview_segment(
        interview_id: str,
        segment_idx: int,
        body: InterviewSegmentPatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Correct one transcribed turn; the edit is marked for the audit trail."""
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            segment = session.scalar(
                select(InterviewSegmentRow).where(
                    InterviewSegmentRow.interview_id == row.id,
                    InterviewSegmentRow.idx == segment_idx,
                )
            )
            if segment is None:
                raise HTTPException(404, "segment not found")
            segment.text = body.text.strip()
            segment.edited = True
            _bump_interview_revision(row)
            session.flush()
            return {
                "idx": segment.idx,
                "speaker": segment.speaker,
                "start_ms": segment.start_ms,
                "end_ms": segment.end_ms,
                "text": segment.text,
                "edited": segment.edited,
            }

    @router.post("/interviews/{interview_id}/analyze", status_code=202)
    def analyze_interview(
        interview_id: str,
        body: InterviewAnalyzeCreate,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Re-run the evidence-anchored analysis over the current transcript."""
        from sixsentences_server.api.studies.jobs import _execute_interview_analysis

        with db_session() as session:
            chat_model = _resolve_chat_model_for(session, ctx, body.model)
            row = _owned_interview(session, interview_id, ctx)
            if row.status != "ready":
                raise HTTPException(409, "the transcript is not ready yet")
            if not _voice_interview_analysis_scope_ready(session, row):
                raise HTTPException(
                    409,
                    {
                        "code": "interview_analysis_scope_required",
                        "message": "Review and reapprove the exact interview-study scope before sending this transcript for analysis.",
                    },
                )
            config = dict(row.config or {})
            if config.get("analyzing"):
                raise HTTPException(409, "an analysis is already running")
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                plan = check_credits(session, org, interview_analysis_cost(plan_for_org(org)))
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            charge_credits(
                session,
                org,
                action="interview",
                credits=interview_analysis_cost(plan),
                model=chat_model.id,
            )
            config["analyzing"] = True
            stages = [dict(stage) for stage in config.get("pipeline", [])]
            for stage in stages:
                if stage.get("id") == "analyze":
                    stage["status"] = "running"
                    stage.pop("detail", None)
            config["pipeline"] = stages
            config["active_stage"] = "analyze"
            try:
                cost_action = begin_ai_action(
                    session,
                    org,
                    action="interview_analysis",
                    resource_type="interview",
                    resource_id=row.id,
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            config["analysis_action_id"] = cost_action.action_id
            analysis_action_id = cost_action.action_id
            row.config = config
            session.flush()
            resolved_id = row.id
            payload = _interview_json(row)
        enqueue_job(
            background,
            _execute_interview_analysis,
            resolved_id,
            chat_model.id,
            analysis_action_id,
            queue_org_id=ctx.org_id,
        )
        return payload

    @router.get("/interviews/{interview_id}/chat")
    def interview_chat_history(
        interview_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            _persist_specialist_terminal_receipts_for_history(
                session,
                kind="interview",
                resource_id=interview_id,
                org_id=ctx.org_id,
                user_id=ctx.user_id,
            )
            messages = session.scalars(
                select(InterviewMessageRow)
                .where(InterviewMessageRow.interview_id == row.id)
                .order_by(InterviewMessageRow.created_at, InterviewMessageRow.id)
            ).all()
            return [
                {
                    "id": message.id,
                    "role": message.role,
                    "content": message.content,
                    "payload": message.payload,
                    "created_at": message.created_at.isoformat(),
                }
                for message in messages
                if _specialist_history_message_visible(message, user_id=ctx.user_id)
            ]

    @router.delete("/interviews/{interview_id}/chat")
    def clear_interview_chat(
        interview_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            interview = _owned_interview(session, interview_id, ctx)
            return _reset_specialist_chat(
                session,
                kind="interview",
                resource_id=interview.public_id,
                resource=interview,
                org_id=ctx.org_id,
            )

    router.post("/interviews/{interview_id}/chat")(interview_chat)

    @router.post("/interviews/{interview_id}/chat/stream")
    def interview_chat_stream(
        interview_id: str,
        body: InterviewChatCreate,
        request: Request,
        ctx: AuthContext = Depends(require_auth),
    ) -> StreamingResponse:
        return _specialist_chat_sse(
            kind="interview",
            resource_id=interview_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            last_event_id=_last_sse_event_id(request),
            worker=lambda: interview_chat(interview_id, body, ctx),
            authorize=lambda session: _owned_interview(session, interview_id, ctx),
        )

    @router.get("/interviews/{interview_id}/audio")
    def interview_audio(
        interview_id: str, request: Request, ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        """Stream the normalized recording; Range requests keep seeking cheap."""
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            if row.audio_removed:
                raise HTTPException(404, "the audio was removed from this interview")
            resolved_id = row.id
            is_live = row.kind == "live"
        path = _interview_audio_path(resolved_id)
        if not path.exists():
            raise HTTPException(404, "no audio yet")
        size = path.stat().st_size
        provenance_headers = (
            {
                "Link": f'</interviews/{interview_id}/audio/provenance>; rel="describedby"; type="application/json"'
            }
            if is_live and audio_provenance_sidecar(path).exists()
            else {}
        )
        range_header = request.headers.get("range", "")
        match = re.fullmatch("bytes=(\\d*)-(\\d*)", range_header.strip())
        if match and (match.group(1) or match.group(2)):
            start = int(match.group(1) or 0)
            end = min(int(match.group(2)) if match.group(2) else size - 1, size - 1)
            if start >= size or end < start:
                raise HTTPException(416, "requested range not satisfiable")
            with path.open("rb") as handle:
                handle.seek(start)
                chunk = handle.read(end - start + 1)
            return Response(
                content=chunk,
                status_code=206,
                media_type="audio/mpeg",
                headers={
                    "Content-Range": f"bytes {start}-{end}/{size}",
                    "Accept-Ranges": "bytes",
                    **provenance_headers,
                },
            )
        return Response(
            content=path.read_bytes(),
            media_type="audio/mpeg",
            headers={"Accept-Ranges": "bytes", **provenance_headers},
        )

    @router.get("/interviews/{interview_id}/audio/provenance")
    def interview_audio_provenance(
        interview_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        """Download the hash-bound sidecar without rewriting an original recording."""
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            path = _interview_audio_path(row.id)
            if row.kind != "live" or row.audio_removed or (not path.exists()):
                raise HTTPException(404, "No audio provenance available.")
        sidecar = audio_provenance_sidecar(path)
        if not sidecar.exists():
            raise HTTPException(404, "No audio provenance available for this earlier recording.")
        return Response(
            sidecar.read_bytes(),
            media_type="application/json",
            headers={
                "Cache-Control": "private, no-store",
                "Content-Disposition": 'attachment; filename="audio.mp3.provenance.json"',
            },
        )

    @router.delete("/interviews/{interview_id}/audio")
    def remove_interview_audio(
        interview_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Delete the recording, keep the transcript: data-minimal by choice."""
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            row.audio_removed = True
            row.byte_size = 0
            _bump_interview_revision(row)
            resolved_id = row.id
            payload = _interview_json(row)
        _interview_audio_path(resolved_id).unlink(missing_ok=True)
        audio_provenance_sidecar(_interview_audio_path(resolved_id)).unlink(missing_ok=True)
        return payload

    @router.get("/interviews/{interview_id}/report")
    def interview_report(
        interview_id: str, format: str = "pdf", ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        """The audit-ready report: metadata and methods disclosure, verified
        analysis, and the full transcript with citable segment anchors."""
        if format not in ("pdf", "tex", "txt"):
            raise HTTPException(422, "format must be pdf, tex or txt")
        settings = get_settings()
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            if row.status != "ready":
                raise HTTPException(409, "the transcript is not ready yet")
            segments = _interview_segment_dicts(session, row.id)
            speakers = dict(row.speakers or {})
            revision = int((row.config or {}).get("revision", 1))
            resolved_id = row.id
            slug = re.sub("[^a-zA-Z0-9]+", "-", row.title).strip("-").lower() or "interview"
            if format == "txt":
                lines = [
                    row.title,
                    "# "
                    + provenance_text(
                        interview_provenance(
                            artifact="interview-transcript", live=row.kind == "live"
                        )
                    ),
                    "",
                ]
                for segment in segments:
                    name = speakers.get(segment["speaker"], segment["speaker"])
                    stamp = format_timestamp(segment["start_ms"])
                    lines.append(f"[{segment['idx']}] {stamp} {name}: {segment['text']}")
                return Response(
                    "\n".join(lines) + "\n",
                    media_type="text/plain; charset=utf-8",
                    headers={
                        "Content-Disposition": f'attachment; filename="{slug}-transcript.txt"'
                    },
                )
            tex = render_report_tex(
                title=row.title,
                language=(row.config or {}).get("ui_language", "en"),
                duration_ms=row.duration_ms,
                speakers=speakers,
                model=row.model,
                created_at=row.created_at,
                generated_at=datetime.now(UTC),
                segments=segments,
                analysis=dict(row.analysis or {}),
                live=row.kind == "live",
            )
        if format == "tex":
            return Response(
                tex,
                media_type="application/x-tex",
                headers={"Content-Disposition": f'attachment; filename="{slug}-report.tex"'},
            )
        cached = _interview_dir(resolved_id) / f"report-{revision}-provenance-v1.pdf"
        if not cached.exists():
            result = compile_document(tex, "", command=settings.tectonic_cmd)
            if not result.ok or not result.pdf:
                logging.getLogger(__name__).warning(
                    "interview report compile failed: %s", result.log_tail[-400:]
                )
                raise HTTPException(500, "The report failed to compile. Try again.")
            for stale in _interview_dir(resolved_id).glob("report-*.pdf"):
                stale.unlink(missing_ok=True)
            cached.write_bytes(result.pdf)
        return Response(
            cached.read_bytes(),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{slug}-report.pdf"'},
        )

    @router.delete("/interviews/{interview_id}")
    def delete_interview(
        interview_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_interview(session, interview_id, ctx)
            if row.status == "pending" or bool((row.config or {}).get("analyzing")):
                raise HTTPException(409, "wait for processing to finish before deleting")
            resolved_id = row.id
            _finish_resource_actions(session, "interview", resolved_id)
            session.execute(
                delete(InterviewSegmentRow).where(InterviewSegmentRow.interview_id == row.id)
            )
            session.execute(
                delete(InterviewMessageRow).where(InterviewMessageRow.interview_id == row.id)
            )
            session.execute(
                delete(WriterInterviewContextRow).where(
                    WriterInterviewContextRow.interview_id == row.id
                )
            )
            linked_voice_sessions = session.scalars(
                select(VoiceSessionRow)
                .where(VoiceSessionRow.interview_id == row.id)
                .with_for_update()
            ).all()
            for linked_voice_session in linked_voice_sessions:
                _minimize_deleted_interview_voice_session(linked_voice_session)
            session.delete(row)
            session.flush()
            _remove_tree_missing_ok(get_settings().data_dir / "interviews" / str(resolved_id))
        return {"ok": True}

    return router

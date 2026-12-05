"""Studies service: helpers helpers."""

import base64
import binascii
import logging
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from sixsentences_server.api.shared.entitlements import _require_capability
from sixsentences_server.api.shared.models import _build_scoped_pool
from sixsentences_server.api.shared.studies import _voice_model_requires_spoken_processing
from sixsentences_server.api.voice_relay import RELAY_TRANSPORT, require_relay_closed_for_settlement
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    CapacityReservationRow,
    InterviewRow,
    InterviewSegmentRow,
    Org,
    SurveyRow,
    VoiceSessionRow,
    VoiceStudyRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    begin_ai_action,
    charge_credits,
    check_credits,
    check_storage_available,
    consume_action_capacity,
    finish_ai_action,
    interview_analysis_cost,
    interview_live_minutes_cost,
    live_analysis_pricing,
    plan_for_org,
    question_cost,
    record_provider_cost,
    settle_live_analysis_capacity,
    settle_stale_voice_session,
)
from sixsentences_server.core.media_provenance import (
    live_audio_metadata,
    write_live_audio_provenance,
)
from sixsentences_server.core.plans import Capability, Plan
from sixsentences_server.core.study_participation import (
    participant_information_gaps,
    voice_participant_information_gaps,
    voice_session_scope_matches,
    voice_session_scope_revision,
    voice_study_participation_ready,
    voice_study_spoken_processing_ready,
)
from sixsentences_server.core.study_participation import (
    voice_study_scope_fingerprint as _voice_study_scope_fingerprint,
)
from sixsentences_server.interviews.analysis import run_interview_analysis
from sixsentences_server.interviews.audio import AudioProcessingError, transcode_to_mp3
from sixsentences_server.interviews.service import interview_pipeline
from sixsentences_server.jobs import JobConfigurationError, enqueue_job
from sixsentences_server.llm.models import AUTO_ID
from sixsentences_server.voice.service import (
    LIVE_ACTION_BUDGET_FACTOR,
    LIVE_MINUTE_COST_USD,
    LIVE_SESSION_MAX_MINUTES,
    LIVE_SESSION_MIN_MINUTES,
    affordable_live_minutes,
    guide_as_text,
)
from sixsentences_server.voice.settlement import (
    customer_relay_cost,
    proportional_voice_credits,
    relay_customer_receipt,
    relay_has_admitted_work,
)


class VoiceTurn(BaseModel):
    role: str = Field(pattern="^(interviewer|participant)$")
    text: str = Field(min_length=1, max_length=4000)
    start_ms: int = Field(default=0, ge=0)
    end_ms: int = Field(default=0, ge=0)


class VoiceSessionFinalize(BaseModel):
    turns: list[VoiceTurn] = Field(default=[], max_length=600)
    duration_ms: int = Field(default=0, ge=0)
    audio_base64: str | None = Field(default=None, max_length=140000000)
    aborted: bool = False


def _require_survey_participant_information(row: SurveyRow) -> None:
    if participant_information_gaps(row.participant_information):
        raise HTTPException(
            409,
            "Complete and review the study's participant information before accepting responses.",
        )


def _normalize_voice_study_limits(row: VoiceStudyRow) -> None:
    """Repair pre-launch limits while preserving the fieldwork invariant."""
    if row.max_session_minutes < LIVE_SESSION_MIN_MINUTES:
        row.max_session_minutes = LIVE_SESSION_MIN_MINUTES
    if row.budget_minutes < row.max_session_minutes:
        row.budget_minutes = row.max_session_minutes


def _require_valid_voice_study_limits(*, max_session_minutes: int, budget_minutes: int) -> None:
    """Reject a study that cannot fund even one session at its saved cap."""
    if budget_minutes < max_session_minutes:
        raise HTTPException(
            422,
            detail={
                "code": "voice_study_budget_below_session_cap",
                "message": "Fieldwork budget must be at least the session cap. Raise the budget or lower the session cap.",
            },
        )


def _owned_voice_study(
    session: Session, study_id: str, ctx: AuthContext, *, for_update: bool = False
) -> VoiceStudyRow:
    statement = select(VoiceStudyRow).where(
        VoiceStudyRow.public_id == study_id, VoiceStudyRow.org_id == ctx.org_id
    )
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    row = session.scalar(statement)
    if row is None:
        raise HTTPException(404, "study not found")
    _normalize_voice_study_limits(row)
    return row


def _ensure_voice_study_mutable(session: Session, row: VoiceStudyRow) -> None:
    """Freeze the study definition while a participant is using it.

    The public start path locks the same study row. Together with the
    status check this prevents consent copy, retention, guide or persona
    changes from racing an already-authorized interview.
    """
    active = session.scalar(
        select(func.count()).where(
            VoiceSessionRow.study_id == row.id,
            VoiceSessionRow.status.in_(("running", "settling")),
        )
    )
    if int(active or 0) > 0:
        raise HTTPException(409, "end active sessions before changing this study")


def _owned_voice_study_for_ai(
    session: Session, study_id: str, ctx: AuthContext, *, for_update: bool = False
) -> VoiceStudyRow:
    _require_capability(session, ctx, Capability.RESEARCH_STUDIO)
    return _owned_voice_study(session, study_id, ctx, for_update=for_update)


def _plan_max_live_session_minutes(plan: Plan) -> int:
    """Maximum interview duration covered by the plan's action budget.

    Gemini rotates an individual WebSocket after roughly ten minutes, but
    session resumption keeps the same provider session and credential. A
    connection lifetime must therefore never become a product cap.
    """
    return max(
        1,
        min(
            LIVE_SESSION_MAX_MINUTES,
            max(1, plan.max_interview_duration_ms // 60000),
            affordable_live_minutes(plan.max_ai_cost_per_action_usd * LIVE_ACTION_BUDGET_FACTOR),
        ),
    )


def _voice_authorized_minutes(
    live: VoiceSessionRow,
    study: VoiceStudyRow,
    reservation: CapacityReservationRow | None,
    plan: Plan,
) -> int:
    """Read the immutable authorization, with legacy-row fallbacks."""
    if live.authorized_duration_ms > 0:
        return max(1, -(-live.authorized_duration_ms // 60000))
    if reservation is not None and reservation.action == "interview_live":
        return max(
            1,
            min(
                study.max_session_minutes,
                affordable_live_minutes(reservation.cost_limit_usd),
            ),
        )
    if reservation is not None and reservation.action == "interview_text_turn":
        return max(
            1,
            min(
                study.max_session_minutes,
                reservation.reserved_credits // max(1, question_cost(plan=plan)),
            ),
        )
    return min(study.max_session_minutes, max(1, plan.max_interview_duration_ms // 60000))


def _study_used_minutes(session: Session, study: VoiceStudyRow) -> int:
    """Conversation minutes consumed: settled sessions exactly, running
    ones at their reserved cap so the budget can never be overrun."""
    rows = session.scalars(
        select(VoiceSessionRow).where(
            VoiceSessionRow.study_id == study.id,
            VoiceSessionRow.kind == "field",
            or_(
                VoiceSessionRow.status.in_(("running", "completed")),
                and_(
                    VoiceSessionRow.status == "aborted",
                    or_(
                        VoiceSessionRow.cost_units > 0,
                        and_(
                            VoiceSessionRow.transport == RELAY_TRANSPORT,
                            VoiceSessionRow.relay_closed_at.is_not(None),
                            VoiceSessionRow.duration_ms > 0,
                        ),
                    ),
                ),
            ),
        )
    ).all()
    org = session.get(Org, study.org_id)
    assert org is not None
    plan = plan_for_org(org)
    used = 0
    for row in rows:
        reservation = session.scalar(
            select(CapacityReservationRow)
            .where(
                CapacityReservationRow.org_id == study.org_id,
                CapacityReservationRow.resource_type == "voice_session",
                CapacityReservationRow.resource_id == str(row.id),
            )
            .order_by(CapacityReservationRow.id.desc())
            .limit(1)
        )
        if row.status == "running":
            if reservation is not None and reservation.status == "active":
                used += _voice_authorized_minutes(row, study, reservation, plan)
            else:
                used += _voice_authorized_minutes(row, study, None, plan)
        elif row.status == "aborted" and row.model != "text":
            if row.transport == RELAY_TRANSPORT and row.relay_closed_at is not None:
                if relay_has_admitted_work(row.relay_state or {}):
                    used += -(-max(0, row.duration_ms) // 60000)
            elif reservation is not None:
                authorized_minutes = _voice_authorized_minutes(row, study, reservation, plan)
                per_minute_units = max(1, reservation.reserved_credits // authorized_minutes)
                used += max(1, -(-row.cost_units // per_minute_units))
            else:
                used += max(1, -(-max(0, row.duration_ms) // 60000))
        else:
            used += -(-max(0, row.duration_ms) // 60000)
    return used


def _voice_study_json(
    row: VoiceStudyRow,
    *,
    session_count: int = 0,
    sessions: list[dict[str, Any]] | None = None,
    invites: list[dict[str, Any]] | None = None,
    used_minutes: int | None = None,
) -> dict[str, Any]:
    scope_fingerprint = _voice_study_scope_fingerprint(row)
    participant_gaps = voice_participant_information_gaps(
        row.participant_information,
        expected_scope_fingerprint=scope_fingerprint,
        study_language=row.language,
    )
    payload: dict[str, Any] = {
        "id": row.public_id,
        "project_id": row.project_id,
        "title": row.title,
        "language": row.language,
        "voice": row.voice,
        "tone": row.tone,
        "mode": row.mode,
        "patience_ms": row.patience_ms,
        "max_session_minutes": row.max_session_minutes,
        "retention": row.retention,
        "guide": dict(row.guide or {"sections": []}),
        "guide_version": row.guide_version,
        "consent_text": row.consent_text,
        "contact_line": row.contact_line,
        "participant_information": dict(row.participant_information or {}),
        "participant_information_ready": not participant_gaps,
        "participant_information_gaps": participant_gaps,
        "spoken_processing_ready": voice_study_spoken_processing_ready(row),
        "budget_minutes": row.budget_minutes,
        "session_count": session_count,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }
    if sessions is not None:
        payload["sessions"] = sessions
    if invites is not None:
        payload["invites"] = invites
    if used_minutes is not None:
        payload["used_minutes"] = used_minutes
    return payload


def _expire_stalled_voice_session(
    session: Session, study: VoiceStudyRow, row: VoiceSessionRow
) -> None:
    """A browser that died without finalizing must not look live forever."""
    if row.status != "running":
        return
    reservation = session.scalar(
        select(CapacityReservationRow).where(
            CapacityReservationRow.resource_type == "voice_session",
            CapacityReservationRow.resource_id == str(row.id),
            CapacityReservationRow.status == "active",
        )
    )
    started = row.started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    org = session.get(Org, study.org_id)
    assert org is not None
    authorized_minutes = _voice_authorized_minutes(row, study, reservation, plan_for_org(org))
    grace = timedelta(minutes=authorized_minutes + 15)
    if datetime.now(UTC) - started > grace:
        if reservation is not None:
            settle_stale_voice_session(session, reservation, row, study)
        else:
            row.status = "aborted"
            row.ended_at = datetime.now(UTC)
            row.error = "The session ended without a result."


def _voice_session_scope_revision(live: VoiceSessionRow) -> str:
    """Return the opaque approved study revision captured at session start."""
    return voice_session_scope_revision(live.consent_snapshot)


def _voice_session_analysis_scope_ready(live: VoiceSessionRow, study: VoiceStudyRow) -> bool:
    """Authorize new transcript egress only for the unchanged approved scope."""
    if not voice_session_scope_matches(study, live.consent_snapshot):
        return False
    if _voice_model_requires_spoken_processing(live.model):
        return voice_study_spoken_processing_ready(study)
    return voice_study_participation_ready(study)


def _settle_voice_session(
    session: Session,
    live: VoiceSessionRow,
    study: VoiceStudyRow,
    body: VoiceSessionFinalize,
    *,
    org: Org,
    ui_language: str,
    audio_blob: bytes | None,
) -> tuple[dict[str, Any], int | None, str]:
    """Settle observed relay cost, materialize the interview and honor retention.
    Returns (payload, interview_id-for-analysis, action_id)."""
    require_relay_closed_for_settlement(live)
    is_relay = live.transport == RELAY_TRANSPORT
    if is_relay:
        state = live.relay_state or {}
        body = body.model_copy(
            update={
                "turns": [VoiceTurn.model_validate(turn) for turn in state.get("turns", [])],
                "duration_ms": max(0, int(state.get("duration_ms", 0))),
            }
        )
    now = datetime.now(UTC)
    reservation = session.scalar(
        select(CapacityReservationRow).where(
            CapacityReservationRow.org_id == org.id,
            CapacityReservationRow.resource_type == "voice_session",
            CapacityReservationRow.resource_id == str(live.id),
            CapacityReservationRow.status == "active",
        )
    )
    plan = plan_for_org(org)
    authorized_minutes = _voice_authorized_minutes(live, study, reservation, plan)
    authorized_duration_ms = authorized_minutes * 60000
    started_at = live.started_at
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    server_elapsed_ms = max(0, int((now - started_at).total_seconds() * 1000))
    last_turn_end_ms = max((turn.end_ms for turn in body.turns), default=0)
    duration = min(
        max(body.duration_ms, last_turn_end_ms, 0 if is_relay else server_elapsed_ms),
        authorized_duration_ms,
    )
    participant_turns = [turn for turn in body.turns if turn.role == "participant"]
    live_credential_issued = bool(
        reservation is not None
        and reservation.action == "interview_live"
        and (live.relay_claimed_at is not None if is_relay else live.provider_token_issues > 0)
    )
    if is_relay and live_credential_issued:
        live_credential_issued = relay_has_admitted_work(live.relay_state or {})
        live.relay_state = relay_customer_receipt(live.relay_state or {})
    billable_duration = max(1, duration) if live_credential_issued else 0
    snapshot_unit_cost = (
        max(1, reservation.reserved_credits // authorized_minutes) if reservation is not None else 0
    )
    voice_pricing: dict[str, Any] | None = None
    if (
        is_relay
        and live.relay_closed_at is not None
        and (reservation is not None)
        and (reservation.action == "interview_live")
    ):
        cost = proportional_voice_credits(
            customer_relay_cost(live.relay_state or {}),
            reserved_credits=reservation.reserved_credits,
            cost_limit_usd=reservation.cost_limit_usd,
        )
        voice_pricing = {
            "policy": "catalog_proportional_v2",
            "voice_action_id": reservation.action_id,
            "reserved_credits": reservation.reserved_credits,
            "cost_limit_usd": reservation.cost_limit_usd,
        }
    elif reservation is not None and reservation.action == "interview_text_turn":
        cost = max(0, live.text_turns_claimed) * snapshot_unit_cost
    else:
        provider_minutes = -(-billable_duration // 60000) if billable_duration else 0
        cost = (
            provider_minutes * snapshot_unit_cost
            if reservation is not None
            else interview_live_minutes_cost(billable_duration, plan)
            if billable_duration
            else 0
        )
    if reservation is not None and cost:
        if voice_pricing is not None:
            charge_credits(
                session,
                org,
                credits=cost,
                action=reservation.action,
                model=live.model,
            )
        else:
            consume_action_capacity(
                session,
                org,
                action_id=reservation.action_id,
                credits=cost,
                action=reservation.action,
                model=live.model,
            )
        if reservation.action == "interview_live":
            provider_credential_count = max(1, min(2, live.provider_token_issues))
            provider_cost = authorized_minutes * LIVE_MINUTE_COST_USD * provider_credential_count
            provider_source = "estimated_cap"
            if is_relay:
                meter = live.relay_state or {}
                provider_credential_count = max(1, int(meter.get("provider_connections", 0)))
                provider_cost = customer_relay_cost(meter)
                provider_source = (
                    "relay_catalog" if meter.get("meter_complete") else "relay_partial"
                )
            record_provider_cost(
                session,
                org_id=org.id,
                action_id=reservation.action_id,
                resource_type="voice_session",
                resource_id=live.id,
                task="interview_live",
                provider="google",
                model=live.model,
                cost_usd=provider_cost,
                cost_source=provider_source,
                request_count=provider_credential_count,
            )
    elif cost:
        charge_credits(
            session,
            org,
            action="interview_text_turn" if live.model == "text" else "interview_live",
            credits=cost,
            model=live.model,
        )
    if body.aborted or not participant_turns or duration < 5000:
        live.status = "aborted"
        live.ended_at = now
        live.duration_ms = duration
        live.cost_units = cost
        if reservation is not None:
            finish_ai_action(session, reservation.action_id)
        return (
            {"status": "aborted", "interview_id": None, "cost_units": cost},
            None,
            "",
        )
    german = study.language == "de"
    speakers = {
        "S1": "KI-Interviewerin" if german else "AI interviewer",
        "S2": live.participant_label,
    }
    interview = InterviewRow(
        org_id=study.org_id,
        project_id=study.project_id,
        kind="live",
        title=f"{study.title} · {live.participant_label}",
        language=study.language,
        model=live.model,
        guide=guide_as_text(dict(study.guide or {}), study.language),
        duration_ms=duration,
        byte_size=0,
        audio_removed=True,
        speakers=speakers,
        status="ready",
        config={
            "pipeline": [],
            "revision": 1,
            "ui_language": ui_language,
            "analyzing": False,
            "segment_count": len(body.turns),
            "session_id": live.public_id,
            "study_id": study.public_id,
            "guide_version": live.guide_version,
            "study_scope_revision": _voice_session_scope_revision(live),
            **({"voice_capacity_pricing": voice_pricing} if voice_pricing else {}),
            "source_integrity": "provider_transcript" if is_relay else "client_reported_unverified",
        },
    )
    session.add(interview)
    session.flush()
    session.add_all(
        [
            InterviewSegmentRow(
                org_id=study.org_id,
                interview_id=interview.id,
                idx=index,
                speaker="S1" if turn.role == "interviewer" else "S2",
                start_ms=max(0, turn.start_ms),
                end_ms=max(turn.start_ms, turn.end_ms),
                text=turn.text.strip()[:4000],
            )
            for index, turn in enumerate(body.turns, start=1)
        ]
    )
    stored_audio = False
    if audio_blob is not None and study.retention == "keep":
        incoming = (
            get_settings().data_dir / "interviews" / "incoming" / f"{secrets.token_hex(8)}.webm"
        )
        incoming.parent.mkdir(parents=True, exist_ok=True)
        incoming.write_bytes(audio_blob)
        try:
            check_storage_available(session, org, len(audio_blob))
            byte_size = transcode_to_mp3(
                incoming,
                _interview_audio_path(interview.id),
                command=get_settings().ffmpeg_cmd,
                metadata=live_audio_metadata(),
            )
            interview.byte_size = byte_size
            interview.audio_removed = False
            stored_audio = True
            try:
                write_live_audio_provenance(_interview_audio_path(interview.id))
            except OSError:
                _interview_audio_path(interview.id).unlink(missing_ok=True)
                interview.byte_size = 0
                interview.audio_removed = True
                stored_audio = False
                logging.getLogger(__name__).exception(
                    "Mixed interview audio provenance could not be stored"
                )
        except (AudioProcessingError, EntitlementError) as exc:
            logging.getLogger(__name__).warning(
                "live session %s audio not stored: %s", live.public_id, exc
            )
        finally:
            incoming.unlink(missing_ok=True)
    live.status = "completed"
    live.ended_at = now
    live.duration_ms = duration
    live.cost_units = cost
    live.interview_id = interview.id
    if reservation is not None:
        finish_ai_action(session, reservation.action_id)
    session.flush()
    payload = {
        "status": "completed",
        "interview_id": interview.public_id,
        "cost_units": cost,
        "audio_stored": stored_audio,
    }
    return (payload, interview.id, "")


def _decoded_session_audio(
    body: VoiceSessionFinalize, *, live: VoiceSessionRow, study: VoiceStudyRow
) -> bytes | None:
    """Decode only a recording that the exact session authorizes."""
    if not body.audio_base64:
        return None
    exact_spoken_scope_approved = bool(
        _voice_model_requires_spoken_processing(live.model)
        and study.retention == "keep"
        and voice_study_spoken_processing_ready(study)
        and voice_session_scope_matches(study, live.consent_snapshot)
    )
    public_audio_approved = bool(
        live.invite_id is not None
        and exact_spoken_scope_approved
        and ((live.consent_snapshot or {}).get("mode") == "live")
        and ((live.consent_snapshot or {}).get("audio_consent_given") is True)
    )
    pilot_audio_approved = bool(live.invite_id is None and exact_spoken_scope_approved)
    if not (public_audio_approved or pilot_audio_approved):
        raise HTTPException(422, "audio recording is not authorized for this session")
    try:
        blob = base64.b64decode(body.audio_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, "invalid audio payload") from exc
    if len(blob) > 100000000:
        raise HTTPException(422, "session recordings are limited to 100 MB")
    return blob


def _mark_live_analysis_scope_required(interview_id: int, org_id: int) -> None:
    """Keep the transcript while recording why automatic analysis stayed local."""
    with db_session() as session:
        interview = session.get(InterviewRow, interview_id)
        if interview is None or interview.org_id != org_id:
            return
        stages = interview_pipeline()
        for stage in stages:
            if stage["id"] == "analyze":
                stage["status"] = "failed"
                stage["detail"] = (
                    "Analysis was not authorized for the current reviewed study scope. The transcript is ready; review and reapprove the exact scope first."
                )
            else:
                stage["status"] = "completed"
        interview.config = {
            **dict(interview.config or {}),
            "pipeline": stages,
            "active_stage": "",
            "analyzing": False,
        }


def _enqueue_live_analysis(background: BackgroundTasks, interview_id: int, org_id: int) -> str:
    from sixsentences_server.api.studies.jobs import _execute_interview_analysis

    try:
        with db_session() as session:
            interview = session.get(InterviewRow, interview_id)
            org = session.get(Org, org_id)
            if interview is None or org is None or interview.org_id != org.id:
                return "unavailable"
            if not _voice_interview_analysis_scope_ready(session, interview):
                stages = interview_pipeline()
                for stage in stages:
                    if stage["id"] == "analyze":
                        stage["status"] = "failed"
                        stage["detail"] = (
                            "Analysis was not authorized for the current reviewed study scope. The transcript is ready; review and reapprove the exact scope first."
                        )
                    else:
                        stage["status"] = "completed"
                interview.config = {
                    **dict(interview.config or {}),
                    "pipeline": stages,
                    "active_stage": "",
                    "analyzing": False,
                }
                return "unavailable"
            pricing = (interview.config or {}).get("voice_capacity_pricing")
            proportional = (
                isinstance(pricing, dict) and pricing.get("policy") == "catalog_proportional_v2"
            )
            if proportional:
                session.scalar(select(Org.id).where(Org.id == org.id).with_for_update())
                session.refresh(interview)
                previous = (interview.config or {}).get("voice_analysis_pricing")
                if isinstance(previous, dict) and previous.get("action_id"):
                    prior = session.scalar(
                        select(CapacityReservationRow).where(
                            CapacityReservationRow.org_id == org.id,
                            CapacityReservationRow.action_id == previous["action_id"],
                            CapacityReservationRow.action == "interview_analysis",
                            CapacityReservationRow.resource_type == "interview",
                            CapacityReservationRow.resource_id == str(interview.id),
                        )
                    )
                    return "queued" if prior is not None and prior.status == "active" else "ready"
            else:
                plan = check_credits(session, org, interview_analysis_cost(plan_for_org(org)))
                charge_credits(
                    session,
                    org,
                    action="interview",
                    credits=interview_analysis_cost(plan),
                    model=AUTO_ID,
                )
            reservation = begin_ai_action(
                session,
                org,
                action="interview_analysis",
                resource_type="interview",
                resource_id=interview.id,
            )
            analysis_pricing: dict[str, Any] | None = None
            if proportional:
                assert isinstance(pricing, dict)
                credits = proportional_voice_credits(
                    reservation.cost_limit_usd,
                    reserved_credits=pricing["reserved_credits"],
                    cost_limit_usd=pricing["cost_limit_usd"],
                )
                check_credits(session, org, credits)
                reservation.reserved_credits = credits
                reservation.remaining_credits = credits
                analysis_pricing = {**pricing, "action_id": reservation.action_id}
            stages = interview_pipeline()
            for stage in stages:
                if stage["id"] == "analyze":
                    stage["status"] = "running"
                else:
                    stage["status"] = "completed"
            interview.config = {
                **dict(interview.config or {}),
                "pipeline": stages,
                "active_stage": "analyze",
                "analyzing": True,
                "analysis_action_id": reservation.action_id,
                **({"voice_analysis_pricing": analysis_pricing} if analysis_pricing else {}),
            }
            enqueue_job(
                background,
                _execute_interview_analysis,
                interview.id,
                AUTO_ID,
                reservation.action_id,
                session=session,
                queue_org_id=org.id,
            )
        return "queued"
    except (EntitlementError, JobConfigurationError):
        with db_session() as session:
            interview = session.get(InterviewRow, interview_id)
            if interview is not None and interview.org_id == org_id:
                stages = interview_pipeline()
                for stage in stages:
                    if stage["id"] == "analyze":
                        stage["status"] = "failed"
                        stage["detail"] = (
                            "Analysis was not authorized. The transcript is ready; retry analysis from the workspace."
                        )
                    else:
                        stage["status"] = "completed"
                interview.config = {
                    **dict(interview.config or {}),
                    "pipeline": stages,
                    "active_stage": "",
                    "analyzing": False,
                }
        return "unavailable"


def _voice_interview_analysis_scope_ready(
    session: Session, interview: InterviewRow, *, for_update: bool = False
) -> bool:
    """Recheck the exact study approval before any new transcript egress."""
    config = dict(interview.config or {})
    study_id = config.get("study_id")
    if not study_id:
        return True
    if not isinstance(study_id, str):
        return False
    statement = select(VoiceStudyRow).where(
        VoiceStudyRow.public_id == study_id, VoiceStudyRow.org_id == interview.org_id
    )
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    study = session.scalar(statement)
    if study is None:
        return False
    interview_revision = str(config.get("study_scope_revision") or "")
    current_revision = str(
        (study.participant_information or {}).get("dpia_public_scope_token") or ""
    )
    if not interview_revision or interview_revision != current_revision:
        return False
    if _voice_model_requires_spoken_processing(interview.model):
        return voice_study_spoken_processing_ready(study)
    return voice_study_participation_ready(study)


def _interview_dir(interview_id: int) -> Path:
    directory = get_settings().data_dir / "interviews" / str(interview_id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _interview_audio_path(interview_id: int) -> Path:
    return _interview_dir(interview_id) / "audio.mp3"


def _interview_stage(
    interview_id: int, stage_id: str, status: str, detail: str | None = None
) -> None:
    """Persist one actual pipeline transition for polling UIs."""
    with db_session() as session:
        row = session.get(InterviewRow, interview_id)
        if row is None:
            return
        config = dict(row.config or {})
        stages = [dict(stage) for stage in config.get("pipeline", [])]
        for stage in stages:
            if stage.get("id") != stage_id:
                continue
            stage["status"] = status
            if detail:
                stage["detail"] = detail[:180]
            else:
                stage.pop("detail", None)
            break
        config["pipeline"] = stages
        config["active_stage"] = stage_id if status == "running" else ""
        row.config = config


def _interview_failed(interview_id: int, message: str) -> None:
    with db_session() as session:
        row = session.get(InterviewRow, interview_id)
        active = str((row.config or {}).get("active_stage") or "") if row else ""
    if active:
        _interview_stage(interview_id, active, "failed", message)
    with db_session() as session:
        row = session.get(InterviewRow, interview_id)
        if row is not None:
            row.status = "error"
            row.error = message
            action_id = str((row.config or {}).get("cost_action_id") or "")
            if action_id:
                finish_ai_action(session, action_id, status="failed")


def _execute_interview_analysis_pass(
    interview_id: int, model_id: str = AUTO_ID, action_id: str = ""
) -> None:
    """Background task: one fresh evidence-anchored analysis pass."""
    with db_session() as preflight_session:
        preflight_row = preflight_session.get(InterviewRow, interview_id)
        if preflight_row is None:
            return
        voice_scoped = bool((preflight_row.config or {}).get("study_id"))
    outcome = "unavailable"
    analysis: dict[str, Any] | None = None
    with db_session() as session:
        dialect = session.get_bind().dialect.name
        if voice_scoped and dialect == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        row = session.scalar(
            select(InterviewRow)
            .where(InterviewRow.id == interview_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            return
        segments = [
            {
                "idx": segment.idx,
                "speaker": segment.speaker,
                "start_ms": segment.start_ms,
                "end_ms": segment.end_ms,
                "text": segment.text,
            }
            for segment in session.scalars(
                select(InterviewSegmentRow)
                .where(InterviewSegmentRow.interview_id == interview_id)
                .order_by(InterviewSegmentRow.idx)
            ).all()
        ]
        speakers = dict(row.speakers or {})
        title = row.title
        guide = row.guide
        ui_language = str((row.config or {}).get("ui_language") or "en")
        org = session.get(Org, row.org_id)
        assert org is not None
        analysis_scope_ready = _voice_interview_analysis_scope_ready(
            session, row, for_update=voice_scoped
        )
        pool = (
            _build_scoped_pool(
                session,
                org,
                action_id=action_id,
                resource_type="interview",
                resource_id=interview_id,
                model_id=model_id,
                isolated_usage=not (voice_scoped and dialect == "sqlite"),
            )
            if action_id and analysis_scope_ready
            else None
        )
        if not analysis_scope_ready:
            outcome = "scope"
        elif pool is None or not segments:
            outcome = "unavailable"
        else:
            try:
                analysis = run_interview_analysis(
                    pool,
                    segments=segments,
                    speakers=speakers,
                    title=title,
                    guide=guide,
                    language=ui_language,
                )
            except Exception:
                logging.getLogger(__name__).exception("interview %s analysis failed", interview_id)
                outcome = "failed"
            else:
                outcome = "completed"
                if live_analysis_pricing(row, action_id) is not None:
                    settle_live_analysis_capacity(session, row, action_id, status="settled")
                    row.analysis = analysis
                    config = dict(row.config or {})
                    stages = [dict(stage) for stage in config.get("pipeline", [])]
                    for stage in stages:
                        if stage.get("id") == "analyze":
                            stage["status"] = "completed"
                            stage["detail"] = (
                                f"{analysis['quotes_verified']} of {analysis['quotes_total']} quotes verified"
                            )
                    row.config = {
                        **config,
                        "pipeline": stages,
                        "active_stage": "",
                        "analyzing": False,
                        "revision": int(config.get("revision", 1)) + 1,
                    }
                    outcome = "completed_proportional"
                else:
                    row.analysis = analysis

    def settle(analyzing_done: bool) -> None:
        with db_session() as session:
            row = session.get(InterviewRow, interview_id)
            if row is None:
                return
            config = dict(row.config or {})
            if live_analysis_pricing(row, action_id) is not None:
                settle_live_analysis_capacity(
                    session,
                    row,
                    action_id,
                    status="settled" if analyzing_done else "failed",
                )
                config = dict(row.config or {})
            config["analyzing"] = False
            config["active_stage"] = ""
            if analyzing_done:
                config["revision"] = int(config.get("revision", 1)) + 1
            row.config = config
            if action_id and live_analysis_pricing(row, action_id) is None:
                finish_ai_action(
                    session, action_id, status="settled" if analyzing_done else "failed"
                )

    if outcome == "scope":
        _interview_stage(
            interview_id,
            "analyze",
            "failed",
            "Analysis requires current approval for the exact interview-study scope.",
        )
        settle(False)
        return
    if outcome == "unavailable":
        _interview_stage(interview_id, "analyze", "failed", "The AI assistant is not available")
        settle(False)
        return
    if outcome == "failed":
        _interview_stage(interview_id, "analyze", "failed", "Analysis failed. Try again.")
        settle(False)
        return
    if outcome == "completed_proportional":
        return
    assert analysis is not None
    _interview_stage(
        interview_id,
        "analyze",
        "completed",
        f"{analysis['quotes_verified']} of {analysis['quotes_total']} quotes verified",
    )
    settle(True)

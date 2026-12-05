"""Studies service: voice routes (10 operations under /voice)."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.entitlements import (
    _finish_resource_actions,
    _http_402,
    _require_capability,
)
from sixsentences_server.api.shared.projects import _owned_project
from sixsentences_server.api.studies.helpers import (
    VoiceSessionFinalize,
    _decoded_session_audio,
    _enqueue_live_analysis,
    _ensure_voice_study_mutable,
    _expire_stalled_voice_session,
    _mark_live_analysis_scope_required,
    _normalize_voice_study_limits,
    _owned_voice_study,
    _owned_voice_study_for_ai,
    _plan_max_live_session_minutes,
    _require_valid_voice_study_limits,
    _settle_voice_session,
    _study_used_minutes,
    _voice_session_analysis_scope_ready,
    _voice_study_json,
)
from sixsentences_server.api.voice_relay import (
    install_voice_relay_routes,
    prepare_voice_relay,
    stop_relay_before_finalize,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext, hash_password
from sixsentences_server.core.db import (
    CapacityReservationRow,
    InterviewRow,
    Org,
    ProviderCostRow,
    VoiceInviteRow,
    VoiceSessionRow,
    VoiceStudyMessageRow,
    VoiceStudyRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    ai_cost_budget_for_org,
    begin_ai_action,
    capacity_budget_for_org,
    check_action_cost,
    check_credits,
    interview_live_minutes_cost,
    plan_for_org,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.core.study_participation import (
    ParticipantInformation,
    voice_participant_information_gaps,
    voice_study_spoken_processing_ready,
)
from sixsentences_server.core.study_participation import (
    invalidate_voice_study_approval as _invalidate_voice_study_approval,
)
from sixsentences_server.core.study_participation import (
    voice_study_assessed_scope as _voice_study_assessed_scope,
)
from sixsentences_server.core.study_participation import (
    voice_study_scope_fingerprint as _voice_study_scope_fingerprint,
)
from sixsentences_server.voice.service import (
    LIVE_MINUTE_COST_USD,
    LIVE_MODEL,
    LIVE_SESSION_MAX_MINUTES,
    LIVE_SESSION_MIN_MINUTES,
    TONES,
    VOICES,
    affordable_live_minutes,
    build_interviewer_prompt,
    default_guide,
    normalize_guide,
)


class VoiceGuideSection(BaseModel):
    title: str = Field(default="", max_length=120)
    question: str = Field(min_length=3, max_length=500)
    probes: list[str] = Field(default=[], max_length=5)
    must_cover: bool = False


class VoiceStudyCreate(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    language: str = Field(default="de", pattern="^(de|en)$")
    project_id: int | None = None


class VoiceStudyPatch(BaseModel):
    title: str | None = Field(default=None, max_length=240)
    language: str | None = Field(default=None, pattern="^(de|en)$")
    voice: str | None = Field(default=None, max_length=40)
    tone: str | None = Field(default=None, max_length=16)
    mode: str | None = Field(default=None, pattern="^(guided|iterative)$")
    patience_ms: int | None = Field(default=None, ge=600, le=3000)
    max_session_minutes: int | None = Field(
        default=None, ge=LIVE_SESSION_MIN_MINUTES, le=LIVE_SESSION_MAX_MINUTES
    )
    retention: str | None = Field(default=None, pattern="^(keep|transcript_only)$")
    consent_text: str | None = Field(default=None, max_length=4000)
    contact_line: str | None = Field(default=None, max_length=240)
    participant_information: ParticipantInformation | None = None
    budget_minutes: int | None = Field(default=None, ge=LIVE_SESSION_MIN_MINUTES, le=6000)
    sections: list[VoiceGuideSection] | None = Field(default=None, max_length=8)
    project_id: int | None = None


class VoiceInviteCreate(BaseModel):
    label: str = Field(default="", max_length=120)
    passcode: str = Field(default="", max_length=120)
    max_sessions: int = Field(default=25, ge=1, le=500)
    expires_in_days: int | None = Field(default=None, ge=1, le=90)


class VoiceInvitePatch(BaseModel):
    active: bool


def _voice_session_json(
    row: VoiceSessionRow,
    interview_public_id: str | None,
    *,
    capacity_budget: int | None = None,
    authorization_percent: float | None = None,
) -> dict[str, Any]:
    return {
        "id": row.public_id,
        "kind": row.kind,
        "status": row.status,
        "participant_label": row.participant_label,
        "guide_version": row.guide_version,
        "duration_ms": row.duration_ms,
        "interview_id": interview_public_id,
        "capacity_percent": round(max(0, row.cost_units) / capacity_budget * 100, 2)
        if capacity_budget
        else 0.0,
        "capacity_authorization_percent": authorization_percent,
        "capacity_accounting": "authorized_session"
        if authorization_percent is not None
        else "usage",
        "started_at": row.started_at.isoformat(),
        "ended_at": row.ended_at.isoformat() if row.ended_at else None,
    }


def _voice_invite_json(row: VoiceInviteRow, used: int) -> dict[str, Any]:
    """Researcher-facing shape without recovering the hashed access code."""
    return {
        "id": row.public_id,
        "label": row.label,
        "passcode": "",
        "passcode_required": bool(row.passcode),
        "max_sessions": row.max_sessions,
        "used_sessions": used,
        "active": row.active,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "created_at": row.created_at.isoformat(),
    }


def _settled_voice_payload(session: Session, live: VoiceSessionRow) -> dict[str, Any]:
    """Reconstruct the first durable outcome for idempotent retries."""
    interview = session.get(InterviewRow, live.interview_id) if live.interview_id else None
    return {
        "status": live.status,
        "interview_id": interview.public_id if interview is not None else None,
        "cost_units": max(0, live.cost_units),
        "audio_stored": bool(interview is not None and (not interview.audio_removed)),
    }


def _require_voice_participant_information(
    study: VoiceStudyRow, *, require_spoken: bool = False
) -> None:
    issues = list(
        voice_participant_information_gaps(
            study.participant_information,
            expected_scope_fingerprint=_voice_study_scope_fingerprint(study),
            study_language=study.language,
        )
    )
    if require_spoken and (not voice_study_spoken_processing_ready(study)):
        issues.append("DPIA approval for spoken audio processing")
    if issues:
        raise HTTPException(
            409,
            {
                "code": "participant_information_required",
                "message": "Complete and review the participant information: " + ", ".join(issues),
            },
        )


def build_router(ctx: AppContext) -> APIRouter:
    """Register the voice routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/voice/config")
    def voice_config(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """What the live interviewer offers on this workspace."""
        with db_session() as session:
            org = session.get(Org, ctx.org_id)
            assert org is not None
            return {
                "configured": get_settings().gemini_enabled,
                "public_spoken_available": get_settings().public_gemini_live_enabled,
                "voices": list(VOICES),
                "tones": list(TONES),
                "min_live_session_minutes": LIVE_SESSION_MIN_MINUTES,
                "max_live_session_minutes": _plan_max_live_session_minutes(plan_for_org(org)),
                "live_capacity_percent_per_minute": LIVE_MINUTE_COST_USD
                / ai_cost_budget_for_org(org)
                * 100
                if ai_cost_budget_for_org(org) > 0
                else None,
            }

    @router.post("/voice/studies", status_code=201)
    def create_voice_study(
        body: VoiceStudyCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """A new interview study, born with a pilotable starter guide."""
        with db_session() as session:
            _require_capability(session, ctx, Capability.RESEARCH_STUDIO)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            if body.project_id is not None:
                _owned_project(session, body.project_id, ctx)
            row = VoiceStudyRow(
                org_id=ctx.org_id,
                project_id=body.project_id,
                title=body.title.strip(),
                language=body.language,
                guide=default_guide(body.language),
                max_session_minutes=_plan_max_live_session_minutes(plan_for_org(org)),
            )
            session.add(row)
            session.flush()
            return _voice_study_json(row)

    @router.get("/voice/studies")
    def list_voice_studies(
        limit: int = 200, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            rows = session.scalars(
                select(VoiceStudyRow)
                .where(VoiceStudyRow.org_id == ctx.org_id)
                .order_by(VoiceStudyRow.id.desc())
                .limit(max(1, min(limit, 500)))
            ).all()
            counts: dict[int, int] = {
                study_id: int(count)
                for study_id, count in session.execute(
                    select(VoiceSessionRow.study_id, func.count())
                    .where(VoiceSessionRow.org_id == ctx.org_id)
                    .group_by(VoiceSessionRow.study_id)
                ).all()
            }
            for row in rows:
                _normalize_voice_study_limits(row)
            return [
                _voice_study_json(row, session_count=int(counts.get(row.id, 0))) for row in rows
            ]

    @router.get("/voice/studies/{study_id}")
    def get_voice_study(study_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_voice_study(session, study_id, ctx)
            sessions = session.scalars(
                select(VoiceSessionRow)
                .where(VoiceSessionRow.study_id == row.id)
                .order_by(VoiceSessionRow.id.desc())
            ).all()
            interviews_by_id = {
                interview.id: interview.public_id
                for interview in session.scalars(
                    select(InterviewRow).where(
                        InterviewRow.id.in_([s.interview_id for s in sessions if s.interview_id])
                    )
                ).all()
            }
            for item in sessions:
                _expire_stalled_voice_session(session, row, item)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            capacity_budget = capacity_budget_for_org(org)
            provider_budget = ai_cost_budget_for_org(org)
            session_resource_ids = [str(item.id) for item in sessions]
            authorization_costs = {
                reservation.resource_id: reservation.cost_limit_usd
                for reservation in session.scalars(
                    select(CapacityReservationRow).where(
                        CapacityReservationRow.org_id == org.id,
                        CapacityReservationRow.resource_type == "voice_session",
                        CapacityReservationRow.action == "interview_live",
                        CapacityReservationRow.resource_id.in_(session_resource_ids),
                    )
                ).all()
            }
            for resource_id, cost in session.execute(
                select(ProviderCostRow.resource_id, func.sum(ProviderCostRow.cost_usd))
                .where(
                    ProviderCostRow.org_id == org.id,
                    ProviderCostRow.resource_type == "voice_session",
                    ProviderCostRow.task == "interview_live",
                    ProviderCostRow.resource_id.in_(session_resource_ids),
                )
                .group_by(ProviderCostRow.resource_id)
            ):
                authorization_costs[resource_id] = max(
                    authorization_costs.get(resource_id, 0.0), float(cost or 0.0)
                )
            invites = session.scalars(
                select(VoiceInviteRow)
                .where(VoiceInviteRow.study_id == row.id)
                .order_by(VoiceInviteRow.id.desc())
            ).all()
            used_by_invite: dict[int, int] = {}
            for item in sessions:
                if item.invite_id and (
                    item.status in ("running", "completed")
                    or (item.status == "aborted" and item.cost_units > 0)
                ):
                    used_by_invite[item.invite_id] = used_by_invite.get(item.invite_id, 0) + 1
            return _voice_study_json(
                row,
                session_count=len(sessions),
                sessions=[
                    _voice_session_json(
                        item,
                        interviews_by_id.get(item.interview_id or -1),
                        capacity_budget=capacity_budget,
                        authorization_percent=round(
                            authorization_costs[str(item.id)] / provider_budget * 100, 2
                        )
                        if item.provider_token_issues > 0
                        and str(item.id) in authorization_costs
                        and (provider_budget > 0)
                        else None,
                    )
                    for item in sessions
                ],
                invites=[
                    _voice_invite_json(invite, used_by_invite.get(invite.id, 0))
                    for invite in invites
                ],
                used_minutes=_study_used_minutes(session, row),
            )

    @router.patch("/voice/studies/{study_id}")
    def patch_voice_study(
        study_id: str,
        body: VoiceStudyPatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Edit guide and persona; guide edits bump the audited version."""
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = _owned_voice_study(session, study_id, ctx, for_update=True)
            _ensure_voice_study_mutable(session, row)
            assessed_scope_before = _voice_study_assessed_scope(row)
            next_max_session_minutes = (
                body.max_session_minutes
                if body.max_session_minutes is not None
                else row.max_session_minutes
            )
            next_budget_minutes = (
                body.budget_minutes if body.budget_minutes is not None else row.budget_minutes
            )
            if body.max_session_minutes is not None:
                org = session.get(Org, ctx.org_id)
                assert org is not None
                plan = plan_for_org(org)
                plan_minutes = _plan_max_live_session_minutes(plan)
                if body.max_session_minutes > plan_minutes:
                    raise _http_402(
                        EntitlementError(
                            f"{plan.name}: live interviews are limited to {plan_minutes} minutes per session."
                        )
                    )
            _require_valid_voice_study_limits(
                max_session_minutes=next_max_session_minutes,
                budget_minutes=next_budget_minutes,
            )
            if "project_id" in body.model_fields_set:
                if body.project_id is not None:
                    _owned_project(session, body.project_id, ctx)
                row.project_id = body.project_id
            if body.title is not None and body.title.strip():
                row.title = body.title.strip()
            if body.language is not None:
                row.language = body.language
            if body.voice is not None:
                if body.voice not in VOICES:
                    raise HTTPException(422, "unknown voice")
                row.voice = body.voice
            if body.tone is not None:
                if body.tone not in TONES:
                    raise HTTPException(422, "unknown tone")
                row.tone = body.tone
            if body.mode is not None:
                row.mode = body.mode
            if body.patience_ms is not None:
                row.patience_ms = body.patience_ms
            if body.max_session_minutes is not None:
                row.max_session_minutes = next_max_session_minutes
            if body.retention is not None:
                row.retention = body.retention
            if body.consent_text is not None:
                row.consent_text = body.consent_text.strip()
            if body.contact_line is not None:
                row.contact_line = body.contact_line.strip()
            if body.participant_information is not None:
                information = body.participant_information.model_dump(
                    exclude={"dpia_scope_fingerprint", "dpia_public_scope_token"}
                )
                information["dpia_scope_fingerprint"] = ""
                information["dpia_public_scope_token"] = ""
                row.participant_information = information
            if body.budget_minutes is not None:
                row.budget_minutes = next_budget_minutes
            if body.sections is not None:
                normalized = normalize_guide(
                    {"sections": [section.model_dump() for section in body.sections]}
                )
                if not normalized["sections"]:
                    raise HTTPException(422, "the guide needs at least one question")
                if normalized != dict(row.guide or {}):
                    row.guide = normalized
                    row.guide_version += 1
            assessed_scope_changed = assessed_scope_before != _voice_study_assessed_scope(row)
            if assessed_scope_changed:
                _invalidate_voice_study_approval(row)
            elif body.participant_information is not None:
                information = dict(row.participant_information or {})
                information["dpia_scope_fingerprint"] = _voice_study_scope_fingerprint(row)
                information["dpia_public_scope_token"] = secrets.token_hex(16)
                row.participant_information = information
            session.flush()
            return _voice_study_json(row)

    @router.delete("/voice/studies/{study_id}")
    def delete_voice_study(
        study_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Remove the study and its session records; interviews stay."""
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = _owned_voice_study(session, study_id, ctx, for_update=True)
            _ensure_voice_study_mutable(session, row)
            live_sessions = session.scalars(
                select(VoiceSessionRow).where(VoiceSessionRow.study_id == row.id)
            ).all()
            for item in live_sessions:
                _finish_resource_actions(session, "voice_session", item.id)
            session.execute(delete(VoiceSessionRow).where(VoiceSessionRow.study_id == row.id))
            session.execute(
                delete(VoiceStudyMessageRow).where(VoiceStudyMessageRow.study_id == row.id)
            )
            session.execute(delete(VoiceInviteRow).where(VoiceInviteRow.study_id == row.id))
            _finish_resource_actions(session, "voice_study", row.id)
            session.delete(row)
        return {"ok": True}

    @router.post("/voice/studies/{study_id}/sessions", status_code=202)
    def start_voice_session(
        study_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Reserve one spoken pilot and issue its single-use app relay ticket."""
        settings = get_settings()
        if not settings.gemini_enabled:
            raise HTTPException(
                409,
                "Spoken interviews are temporarily unavailable. Please try again later.",
            )
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = _owned_voice_study_for_ai(session, study_id, ctx, for_update=True)
            _require_voice_participant_information(row, require_spoken=True)
            if not (row.guide or {}).get("sections"):
                raise HTTPException(409, "the guide needs at least one question")
            org = session.get(Org, ctx.org_id)
            assert org is not None
            plan = plan_for_org(org)
            authorized_minutes = min(row.max_session_minutes, _plan_max_live_session_minutes(plan))
            try:
                check_credits(
                    session,
                    org,
                    interview_live_minutes_cost(authorized_minutes * 60000, plan),
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            prompt = build_interviewer_prompt(
                title=row.title,
                language=row.language,
                tone=row.tone,
                guide=dict(row.guide or {}),
                max_session_minutes=authorized_minutes,
                mode=row.mode,
            )
            live = VoiceSessionRow(
                org_id=ctx.org_id,
                study_id=row.id,
                model=LIVE_MODEL,
                guide_version=row.guide_version,
                prompt=prompt,
                participant_label="Pilot",
                consent_snapshot={
                    "mode": "pilot",
                    "study_scope_revision": str(
                        (row.participant_information or {}).get("dpia_public_scope_token") or ""
                    ),
                },
                authorized_duration_ms=authorized_minutes * 60000,
            )
            session.add(live)
            session.flush()
            try:
                action_row = begin_ai_action(
                    session,
                    org,
                    action="interview_live",
                    resource_type="voice_session",
                    resource_id=live.id,
                    reserve_credits=interview_live_minutes_cost(authorized_minutes * 60000, plan),
                )
                affordable_minutes = affordable_live_minutes(action_row.cost_limit_usd)
                if affordable_minutes < LIVE_SESSION_MIN_MINUTES:
                    raise EntitlementError(
                        "Die verfügbare KI-Kapazität reicht gerade nicht für ein 30-minütiges Sprachinterview. Bitte fügen Sie Kapazität hinzu oder versuchen Sie es später erneut."
                        if row.language == "de"
                        else "The available AI capacity cannot currently cover a 30-minute spoken interview. Add capacity or try again later.",
                        code="capacity_exhausted",
                    )
                authorized_minutes = min(authorized_minutes, affordable_minutes)
                reserved_units = interview_live_minutes_cost(authorized_minutes * 60000, plan)
                action_row.reserved_credits = reserved_units
                action_row.remaining_credits = reserved_units
                action_row.cost_limit_usd = min(
                    action_row.cost_limit_usd, authorized_minutes * LIVE_MINUTE_COST_USD
                )
                check_action_cost(
                    session,
                    action_row.action_id,
                    authorized_minutes * LIVE_MINUTE_COST_USD,
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            prompt = build_interviewer_prompt(
                title=row.title,
                language=row.language,
                tone=row.tone,
                guide=dict(row.guide or {}),
                max_session_minutes=authorized_minutes,
                mode=row.mode,
            )
            live.prompt = prompt
            live.authorized_duration_ms = authorized_minutes * 60000
            relay_config = prepare_voice_relay(live, row, action_row, user_id=ctx.user_id)
            return {
                "id": live.public_id,
                "mode": "live",
                **relay_config,
                "model": LIVE_MODEL,
                "language": row.language,
                "max_session_minutes": authorized_minutes,
                "retention": row.retention,
            }

    @router.post("/voice/sessions/{session_id}/finalize")
    def finalize_voice_session(
        session_id: str,
        body: VoiceSessionFinalize,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Settle the session and materialize it as a live interview with
        segments from both transcription streams; the evidence-bound
        analysis then runs like for any uploaded interview."""
        stop_relay_before_finalize(session_id, org_id=ctx.org_id)
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            live = session.scalar(
                select(VoiceSessionRow)
                .where(
                    VoiceSessionRow.public_id == session_id,
                    VoiceSessionRow.org_id == ctx.org_id,
                )
                .with_for_update()
            )
            if live is None:
                raise HTTPException(404, "session not found")
            if live.status != "running":
                return _settled_voice_payload(session, live)
            study = session.get(VoiceStudyRow, live.study_id)
            assert study is not None
            audio_blob = _decoded_session_audio(body, live=live, study=study)
            analysis_scope_ready = _voice_session_analysis_scope_ready(live, study)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            payload, interview_id, _action_id = _settle_voice_session(
                session,
                live,
                study,
                body,
                org=org,
                ui_language=ctx.language,
                audio_blob=audio_blob,
            )
        if interview_id is not None:
            if analysis_scope_ready:
                _enqueue_live_analysis(background, interview_id, ctx.org_id)
            else:
                _mark_live_analysis_scope_required(interview_id, ctx.org_id)
        return payload

    @router.post("/voice/studies/{study_id}/invites", status_code=201)
    def create_voice_invite(
        study_id: str,
        body: VoiceInviteCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """A shareable /talk link for participants; the token is the URL."""
        with db_session() as session:
            study = _owned_voice_study_for_ai(session, study_id, ctx)
            _require_voice_participant_information(study)
            invite = VoiceInviteRow(
                org_id=ctx.org_id,
                study_id=study.id,
                label=body.label.strip(),
                passcode=hash_password(body.passcode.strip()) if body.passcode.strip() else "",
                max_sessions=body.max_sessions,
                expires_at=datetime.now(UTC) + timedelta(days=body.expires_in_days)
                if body.expires_in_days
                else None,
            )
            session.add(invite)
            session.flush()
            return _voice_invite_json(invite, 0)

    @router.patch("/voice/invites/{invite_id}")
    def patch_voice_invite(
        invite_id: str,
        body: VoiceInvitePatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            invite = session.scalar(
                select(VoiceInviteRow).where(
                    VoiceInviteRow.public_id == invite_id,
                    VoiceInviteRow.org_id == ctx.org_id,
                )
            )
            if invite is None:
                raise HTTPException(404, "invite not found")
            if body.active:
                _require_capability(session, ctx, Capability.RESEARCH_STUDIO)
                study = session.get(VoiceStudyRow, invite.study_id)
                assert study is not None
                _require_voice_participant_information(study)
            invite.active = body.active
            used = session.scalar(
                select(func.count()).where(
                    VoiceSessionRow.invite_id == invite.id,
                    or_(
                        VoiceSessionRow.status.in_(("running", "completed")),
                        and_(
                            VoiceSessionRow.status == "aborted",
                            VoiceSessionRow.cost_units > 0,
                        ),
                    ),
                )
            )
            return _voice_invite_json(invite, int(used or 0))

    return router


def install_routes(app: FastAPI) -> None:
    """Install the routes this module registers on the application directly."""
    install_voice_relay_routes(app)

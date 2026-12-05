"""Studies service: jobs helpers."""

import logging
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from sixsentences_server.api.shared.documents import _capture_transaction_lock
from sixsentences_server.api.shared.models import _build_scoped_pool
from sixsentences_server.api.studies.helpers import (
    _execute_interview_analysis_pass,
    _interview_audio_path,
    _interview_dir,
    _interview_failed,
    _interview_stage,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.db import (
    BrainstormProjectSynthesisRow,
    CapacityReservationRow,
    InterviewRow,
    InterviewSegmentRow,
    LiveCompanionAskRow,
    Org,
    User,
    db_session,
)
from sixsentences_server.core.entitlements import (
    charge_credits,
    check_action_cost,
    finish_ai_action,
    interview_minutes_cost,
    live_analysis_pricing,
    plan_for_org,
    record_provider_cost,
    settle_live_analysis_capacity,
)
from sixsentences_server.interviews.analysis import run_interview_analysis
from sixsentences_server.interviews.audio import (
    CHUNK_SECONDS,
    AudioProcessingError,
    chunk_starts,
    cut_chunk,
    probe_duration_ms,
    transcode_to_mp3,
)
from sixsentences_server.interviews.live import (
    LIVE_ASK_MODEL_ID,
    execute_live_companion_ask,
    execute_project_brainstorm_synthesis,
)
from sixsentences_server.interviews.service import (
    TranscriptionError,
    context_tail,
    default_speaker_names,
    format_timestamp,
    merge_segments,
    resolve_transcribe_model,
    transcribe_chunk,
    transcribe_model_ids,
)
from sixsentences_server.llm.base import LLMConfigError
from sixsentences_server.llm.models import AUTO_ID
from sixsentences_server.llm.pool import LLMPool
from sixsentences_server.mail import MailDeliveryError, send_email, voice_session_email


def _execute_interview(interview_id: int) -> None:
    """Background task: normalize, chunk-transcribe, structure and analyze
    one uploaded interview recording, persisting honest per-stage progress."""
    settings = get_settings()
    provider = "google" if settings.gemini_enabled else ""
    api_key = settings.gemini_egress_api_key
    if not provider or not api_key:
        _interview_failed(
            interview_id,
            "Interview transcription is temporarily unavailable. Please try again later.",
        )
        return
    with db_session() as session:
        row = session.get(InterviewRow, interview_id)
        if row is None:
            return
        language = row.language
        model = row.model.removeprefix("google/")
        if model not in {
            resolve_transcribe_model(picker_id, "google") for picker_id in transcribe_model_ids()
        }:
            _interview_failed(
                interview_id,
                "This recording needs an updated transcription model. Please upload it again.",
            )
            return
        row.model = model
        guide = row.guide
        title = row.title
        ui_language = str((row.config or {}).get("ui_language") or "en")
        action_id = str((row.config or {}).get("cost_action_id") or "")
        if not action_id:
            _interview_failed(
                interview_id,
                "This transcription has no active cost authorization. Upload it again.",
            )
            return

    def before_provider_request(projected_cost_usd: float) -> None:
        if not action_id:
            return
        with db_session() as cost_session:
            check_action_cost(cost_session, action_id, projected_cost_usd)

    def record_cost(task: str, billed_model: str, cost_usd: float, source: str) -> None:
        if not action_id:
            return
        with db_session() as cost_session:
            current = cost_session.get(InterviewRow, interview_id)
            if current is None:
                return
            record_provider_cost(
                cost_session,
                org_id=current.org_id,
                action_id=action_id,
                resource_type="interview",
                resource_id=interview_id,
                task=task,
                provider=provider,
                model=billed_model,
                cost_usd=cost_usd,
                cost_source=source,
            )

    directory = _interview_dir(interview_id)
    audio = _interview_audio_path(interview_id)
    try:
        _interview_stage(interview_id, "prepare", "running")
        source = next((path for path in directory.glob("source.*") if path.is_file()), None)
        if source is None:
            raise AudioProcessingError("The uploaded recording is missing. Upload it again.")
        byte_size = transcode_to_mp3(source, audio, command=settings.ffmpeg_cmd)
        duration_ms = probe_duration_ms(audio, command=settings.ffprobe_cmd)
        source.unlink(missing_ok=True)
        with db_session() as session:
            row = session.get(InterviewRow, interview_id)
            if row is None:
                return
            row.byte_size = byte_size
            row.duration_ms = duration_ms
        _interview_stage(interview_id, "prepare", "completed")
        starts = chunk_starts(duration_ms)
        chunks: list[list[dict[str, Any]]] = []
        tail = ""
        for index, start in enumerate(starts, start=1):
            _interview_stage(
                interview_id,
                "transcribe",
                "running",
                f"Part {index} of {len(starts)}" if len(starts) > 1 else None,
            )
            if len(starts) == 1:
                part = audio
            else:
                part = directory / f"chunk-{index}.mp3"
                cut_chunk(audio, start, CHUNK_SECONDS, part, command=settings.ffmpeg_cmd)
            try:
                try:
                    segments = transcribe_chunk(
                        part,
                        api_key=api_key,
                        model=model,
                        provider=provider,
                        language=language,
                        offset_ms=start * 1000,
                        context_tail=tail,
                        before_request=before_provider_request,
                        on_cost=record_cost,
                    )
                except TypeError as exc:
                    if "unexpected keyword argument" not in str(exc):
                        raise
                    before_provider_request(0.03)
                    segments = transcribe_chunk(
                        part,
                        api_key=api_key,
                        model=model,
                        provider=provider,
                        language=language,
                        offset_ms=start * 1000,
                        context_tail=tail,
                    )
                    record_cost("interview_transcription", model, 0.03, "catalog")
            finally:
                if part != audio:
                    part.unlink(missing_ok=True)
            chunks.append(segments)
            tail = context_tail(segments)
        merged = merge_segments(chunks)
        if not merged:
            raise TranscriptionError(
                "The recording produced an empty transcript. Check that it contains audible speech and try again."
            )
        _interview_stage(interview_id, "transcribe", "completed", f"{len(merged)} segments")
        _interview_stage(interview_id, "structure", "running")
        speakers = default_speaker_names(merged)
        with db_session() as session:
            row = session.get(InterviewRow, interview_id)
            if row is None:
                return
            session.execute(
                delete(InterviewSegmentRow).where(InterviewSegmentRow.interview_id == interview_id)
            )
            session.add_all(
                [
                    InterviewSegmentRow(
                        org_id=row.org_id,
                        interview_id=interview_id,
                        idx=segment["idx"],
                        speaker=segment["speaker"],
                        start_ms=segment["start_ms"],
                        end_ms=segment["end_ms"],
                        text=segment["text"],
                    )
                    for segment in merged
                ]
            )
            row.speakers = speakers
            config = dict(row.config or {})
            config["segment_count"] = len(merged)
            row.config = config
            org = session.get(Org, row.org_id)
            assert org is not None
            charge_credits(
                session,
                org,
                action="interview",
                credits=interview_minutes_cost(duration_ms, plan_for_org(org)),
                model=model,
            )
        _interview_stage(interview_id, "structure", "completed")
        _interview_stage(interview_id, "analyze", "running")
        with db_session() as session:
            current = session.get(InterviewRow, interview_id)
            org = session.get(Org, current.org_id) if current is not None else None
            pool = (
                _build_scoped_pool(
                    session,
                    org,
                    action_id=action_id,
                    resource_type="interview",
                    resource_id=interview_id,
                    isolated_usage=True,
                )
                if action_id and org is not None
                else None
            )
        if pool is None:
            _interview_stage(
                interview_id, "analyze", "skipped", "The AI assistant is not configured"
            )
        else:
            try:
                analysis = run_interview_analysis(
                    pool,
                    segments=merged,
                    speakers=speakers,
                    title=title,
                    guide=guide,
                    language=ui_language,
                )
                with db_session() as session:
                    row = session.get(InterviewRow, interview_id)
                    if row is not None:
                        row.analysis = analysis
                _interview_stage(
                    interview_id,
                    "analyze",
                    "completed",
                    f"{analysis['quotes_verified']} of {analysis['quotes_total']} quotes verified",
                )
            except Exception:
                logging.getLogger(__name__).exception("interview %s analysis failed", interview_id)
                _interview_stage(
                    interview_id,
                    "analyze",
                    "failed",
                    "Analysis failed; the transcript is ready. Run it again from the workspace.",
                )
        with db_session() as session:
            row = session.get(InterviewRow, interview_id)
            if row is not None:
                row.status = "ready"
                row.error = ""
                config = dict(row.config or {})
                config["active_stage"] = ""
                row.config = config
                if action_id:
                    finish_ai_action(session, action_id)
    except (AudioProcessingError, TranscriptionError) as exc:
        _interview_failed(interview_id, str(exc))
    except Exception:
        logging.getLogger(__name__).exception("interview %s failed", interview_id)
        _interview_failed(
            interview_id,
            "Transcription stopped unexpectedly. Upload the recording again.",
        )


def _execute_interview_analysis(
    interview_id: int, model_id: str = AUTO_ID, action_id: str = ""
) -> None:
    """Run one analysis; automatic relay analyses settle their observed cost."""
    with db_session() as session:
        row = session.get(InterviewRow, interview_id)
        if row is None:
            return
        proportional = live_analysis_pricing(row, action_id) is not None
        org_id = row.org_id
    if not proportional:
        _execute_interview_analysis_pass(interview_id, model_id, action_id)
        return
    with db_session() as guard:
        if guard.get_bind().dialect.name == "postgresql":
            _capture_transaction_lock(guard, org_id, f"voice-analysis:{action_id}")
        reservation = guard.scalar(
            select(CapacityReservationRow).where(
                CapacityReservationRow.org_id == org_id,
                CapacityReservationRow.action_id == action_id,
                CapacityReservationRow.action == "interview_analysis",
                CapacityReservationRow.resource_type == "interview",
                CapacityReservationRow.resource_id == str(interview_id),
            )
        )
        if reservation is None or reservation.status != "active":
            return
        try:
            _execute_interview_analysis_pass(interview_id, model_id, action_id)
        except Exception:
            logging.getLogger(__name__).exception("interview %s analysis failed", interview_id)
            _interview_stage(interview_id, "analyze", "failed", "Analysis failed. Try again.")
        finally:
            with db_session() as session:
                row = session.get(InterviewRow, interview_id)
                if row is not None and row.org_id == org_id:
                    settle_live_analysis_capacity(session, row, action_id, status="failed")
                    if (row.config or {}).get("analysis_action_id") == action_id:
                        row.config = {
                            **dict(row.config or {}),
                            "analyzing": False,
                            "active_stage": "",
                        }


def _notify_voice_session(
    org_id: int,
    study_title: str,
    participant_label: str,
    duration_ms: int,
    interview_public_id: str,
) -> None:
    """One review-nudge email to the workspace owner per field interview.
    Delivery is best effort; a mail problem never touches the session."""
    settings = get_settings()
    with db_session() as session:
        owner = session.scalar(select(User).where(User.org_id == org_id, User.role == "owner"))
    if owner is None:
        return
    try:
        send_email(
            owner.email,
            voice_session_email(
                study_title=study_title,
                participant_label=participant_label,
                duration_label=format_timestamp(duration_ms),
                interview_url=f"{settings.app_url}/interviews/{interview_public_id}",
            ),
            settings=settings,
        )
    except MailDeliveryError:
        logging.getLogger(__name__).warning("voice session mail for org %s failed", org_id)


def _execute_live_companion_ask(ask_id: int) -> None:
    """Run one durable, frozen Live Companion answer on the chat lane."""

    def pool_factory(
        session: Session, org: Org, ask: LiveCompanionAskRow, action_id: str
    ) -> LLMPool:
        pool = _build_scoped_pool(
            session,
            org,
            action_id=action_id,
            resource_type="live_companion_session",
            resource_id=ask.session_id,
            model_id=LIVE_ASK_MODEL_ID,
            isolated_usage=session.get_bind().dialect.name != "sqlite",
        )
        if pool is None:
            raise LLMConfigError("no model provider configured")
        return pool

    execute_live_companion_ask(ask_id, pool_factory=pool_factory)


def _execute_project_brainstorm_synthesis(synthesis_id: int) -> None:
    """Run one frozen creator-private project synthesis on the chat lane."""

    def pool_factory(
        session: Session,
        org: Org,
        synthesis: BrainstormProjectSynthesisRow,
        action_id: str,
    ) -> LLMPool:
        pool = _build_scoped_pool(
            session,
            org,
            action_id=action_id,
            resource_type="brainstorm_project_document",
            resource_id=synthesis.document_id,
            model_id=LIVE_ASK_MODEL_ID,
            isolated_usage=session.get_bind().dialect.name != "sqlite",
        )
        if pool is None:
            raise LLMConfigError("no model provider configured")
        return pool

    execute_project_brainstorm_synthesis(synthesis_id, pool_factory=pool_factory)

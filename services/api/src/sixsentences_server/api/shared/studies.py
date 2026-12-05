"""Studies helpers used by several services; they become service APIs once databases separate."""

from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import InterviewRow, InterviewSegmentRow, SurveyRow


def _owned_survey(session: Session, survey_id: str, ctx: AuthContext) -> SurveyRow:
    row = session.scalar(
        select(SurveyRow).where(SurveyRow.public_id == survey_id, SurveyRow.org_id == ctx.org_id)
    )
    if row is None and survey_id.isdigit():
        candidate = session.get(SurveyRow, int(survey_id))
        row = candidate if candidate is not None and candidate.org_id == ctx.org_id else None
    if row is None:
        raise HTTPException(404, "survey not found")
    return row


def _owned_interview(session: Session, interview_id: str, ctx: AuthContext) -> InterviewRow:
    row = session.scalar(
        select(InterviewRow).where(
            InterviewRow.public_id == interview_id,
            InterviewRow.org_id == ctx.org_id,
        )
    )
    if row is None and interview_id.isdigit():
        row = session.get(InterviewRow, int(interview_id))
    if row is None or row.org_id != ctx.org_id:
        raise HTTPException(404, "interview not found")
    return row


def _interview_segment_dicts(session: Session, interview_id: int) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(InterviewSegmentRow)
        .where(InterviewSegmentRow.interview_id == interview_id)
        .order_by(InterviewSegmentRow.idx)
    ).all()
    return [
        {
            "idx": row.idx,
            "speaker": row.speaker,
            "start_ms": row.start_ms,
            "end_ms": row.end_ms,
            "text": row.text,
            "edited": row.edited,
        }
        for row in rows
    ]


def _voice_model_requires_spoken_processing(model: str) -> bool:
    """Classify immutable session evidence independently of today's model ID.

    Text participation is persisted explicitly as ``text``. Every other
    historical voice-session model therefore stays subject to the stronger
    spoken-processing approval even after a provider model is replaced.
    """
    return model != "text"

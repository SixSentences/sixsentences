"""Writing service: helpers helpers."""

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.api.shared.studies import _voice_model_requires_spoken_processing
from sixsentences_server.api.shared.writer import _writer_project_files
from sixsentences_server.config import get_settings
from sixsentences_server.core.db import (
    InterviewRow,
    VoiceStudyRow,
    WriterCommentRow,
    WriterDocumentRow,
    WriterSnapshotRow,
    WriterTemplateOriginRow,
)
from sixsentences_server.core.models import WorkRecord
from sixsentences_server.core.study_participation import (
    voice_study_participation_ready,
    voice_study_spoken_processing_ready,
)
from sixsentences_server.reporting.exports import _citation_key
from sixsentences_server.writer.intelligence import snapshot_summary
from sixsentences_server.writer.project_import import LatexProjectImportError, import_latex_project
from sixsentences_server.writer.service import parse_errors


class WriterCommentCreate(BaseModel):
    author_label: str = Field(default="", max_length=120)
    author_key: str = Field(default="", max_length=120)
    quote: str = Field(default="", max_length=2000)
    anchor_prefix: str = Field(default="", max_length=500)
    anchor_suffix: str = Field(default="", max_length=500)
    anchor_revision: str = Field(default="", max_length=80)
    page: int | None = Field(default=None, ge=1, le=2000)
    content: str = Field(min_length=1, max_length=4000)
    password: str = Field(default="", max_length=120)


def _writer_conflict(
    *, path: str, revision: int, content: str, updated_by: int | None
) -> HTTPException:
    return HTTPException(
        409,
        detail={
            "code": "writer_revision_conflict",
            "path": path,
            "revision": revision,
            "content": content,
            "updated_by": updated_by,
            "message": "Another author changed the same passage. Compare both drafts before choosing what to keep.",
        },
    )


def _writer_citation_rows(works: list[WorkRecord]) -> list[dict[str, Any]]:
    used: set[str] = set()
    return [
        {
            "key": _citation_key(work, used),
            "title": work.title,
            "authors": work.authors[:4],
            "year": work.year,
            "venue": work.venue,
            "is_retracted": work.is_retracted,
        }
        for work in works
    ]


def _writer_sources_dir(doc_id: int) -> Path:
    directory = get_settings().data_dir / "writer" / str(doc_id) / "sources"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _writer_template_dir(template_id: int, *, create: bool = False) -> Path:
    directory = get_settings().data_dir / "writer_templates" / str(template_id)
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory


def _writer_template_package_path(
    template_id: int, package_filename: str, *, create: bool = False
) -> Path:
    suffix = Path(package_filename).suffix.lower()
    if suffix not in {".zip", ".tex", ".latex"}:
        suffix = ".zip"
    return _writer_template_dir(template_id, create=create) / f"project{suffix}"


def _load_template_project(
    origin: WriterTemplateOriginRow,
) -> tuple[str, list[tuple[str, str]], list[tuple[str, bytes]]]:
    package_path = _writer_template_package_path(origin.template_id, origin.package_filename)
    try:
        blob = package_path.read_bytes()
    except OSError as exc:
        raise HTTPException(
            409,
            "the linked template package is unavailable; import the source again",
        ) from exc
    if hashlib.sha256(blob).hexdigest() != origin.package_sha256:
        raise HTTPException(
            409,
            "the linked template package failed its integrity check; import it again",
        )
    try:
        _title, main, files, assets = import_latex_project(blob, origin.package_filename)
    except LatexProjectImportError as exc:
        raise HTTPException(409, "the linked template package is no longer valid") from exc
    return (main, files, assets)


def _writer_pdf_path(doc_id: int) -> Path:
    directory = get_settings().data_dir / "writer"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{doc_id}.pdf"


def _writer_synctex_path(doc_id: int) -> Path:
    directory = get_settings().data_dir / "writer"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{doc_id}.synctex.gz"


def _snapshot_files(row: WriterSnapshotRow) -> dict[str, str]:
    files = dict(row.files or {})
    files.setdefault("main.tex", row.content)
    return files


def _create_project_snapshot(
    session: Session,
    doc: WriterDocumentRow,
    note: str,
    *,
    created_by: int | None = None,
) -> WriterSnapshotRow:
    files = _writer_project_files(session, doc)
    previous = session.scalar(
        select(WriterSnapshotRow)
        .where(WriterSnapshotRow.document_id == doc.id)
        .order_by(WriterSnapshotRow.id.desc())
    )
    summary, changes = snapshot_summary(
        files, _snapshot_files(previous) if previous is not None else None
    )
    snapshot = WriterSnapshotRow(
        org_id=doc.org_id,
        document_id=doc.id,
        content=doc.content,
        files=files,
        note=note,
        semantic_summary=summary,
        changes=changes,
        created_by=created_by,
    )
    session.add(snapshot)
    return snapshot


def _writer_json(
    doc: WriterDocumentRow, *, full: bool, access_role: str = "owner"
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": doc.id,
        "public_id": doc.public_id,
        "project_id": doc.project_id,
        "title": doc.title,
        "run_ids": list(doc.run_ids or []),
        "dataset_ids": list(doc.dataset_ids or []),
        "compile_status": doc.compile_status,
        "is_demo": doc.is_demo,
        "revision": doc.revision,
        "access_role": access_role,
        "created_by": doc.created_by,
        "updated_by": doc.updated_by,
        "derived_from_document_id": doc.derived_from_document_id,
        "target_template": doc.target_template,
        "retarget_report": dict(doc.retarget_report or {}),
        "created_at": doc.created_at.isoformat(),
        "updated_at": doc.updated_at.isoformat(),
    }
    if full:
        payload["content"] = doc.content
        payload["compile_log"] = doc.compile_log
        payload["compile_errors"] = (
            parse_errors(doc.compile_log) if doc.compile_status == "error" else []
        )
    return payload


def _comment_json(row: WriterCommentRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "author_label": row.author_label or "Reviewer",
        "author_key": row.author_key,
        "color_index": row.color_index,
        "quote": row.quote,
        "anchor_prefix": row.anchor_prefix,
        "anchor_suffix": row.anchor_suffix,
        "anchor_revision": row.anchor_revision,
        "page": row.page,
        "content": row.content,
        "status": row.status,
        "created_at": row.created_at.isoformat(),
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
    }


def _comment_color(author_key: str, author_label: str) -> int:
    """Stable reviewer color without trusting a client-selected palette slot."""
    identity = (author_key.strip() or author_label.strip() or "reviewer").casefold()
    digest = hashlib.sha256(identity.encode("utf-8")).digest()
    return digest[0] % 6


def _new_comment(
    *,
    org_id: int,
    document_id: int,
    share_id: int | None,
    body: WriterCommentCreate,
    author_label: str | None = None,
    author_key: str | None = None,
) -> WriterCommentRow:
    label = (author_label if author_label is not None else body.author_label).strip()[:120]
    key = (author_key if author_key is not None else body.author_key).strip()[:120]
    return WriterCommentRow(
        org_id=org_id,
        document_id=document_id,
        share_id=share_id,
        author_label=label or "Reviewer",
        author_key=key,
        color_index=_comment_color(key, label),
        quote=body.quote.strip()[:2000],
        anchor_prefix=body.anchor_prefix.strip()[-500:],
        anchor_suffix=body.anchor_suffix.strip()[:500],
        anchor_revision=body.anchor_revision.strip()[:80],
        page=body.page,
        content=body.content.strip()[:4000],
    )


def _raise_writer_interview_processing_scope_required() -> NoReturn:
    raise HTTPException(
        409,
        {
            "code": "interview_processing_scope_required",
            "message": "Review and reapprove the exact interview-study scope before sending this interview evidence to an AI provider.",
        },
    )


def _raise_writer_interview_context_changed() -> NoReturn:
    raise HTTPException(
        409,
        {
            "code": "writer_interview_context_changed",
            "message": "The linked interview evidence changed while this answer was being prepared. Run the request again against the current context.",
        },
    )


def _writer_interview_voice_scope_reference(
    interview: InterviewRow,
) -> tuple[str, str] | None:
    """Return the immutable study receipt carried by voice-derived evidence."""
    config = dict(interview.config or {})
    raw_study_id = config.get("study_id")
    if not raw_study_id:
        if interview.kind == "live":
            _raise_writer_interview_processing_scope_required()
        return None
    if not isinstance(raw_study_id, str) or not raw_study_id.strip():
        _raise_writer_interview_processing_scope_required()
    raw_scope_revision = config.get("study_scope_revision")
    if not isinstance(raw_scope_revision, str) or not raw_scope_revision:
        _raise_writer_interview_processing_scope_required()
    return (raw_study_id, raw_scope_revision)


def _lock_writer_interview_rows(
    session: Session, *, org_id: int, interview_ids: Sequence[int]
) -> dict[int, InterviewRow]:
    """Lock linked interviews in one deterministic order."""
    ordered_ids = sorted(set(interview_ids))
    if not ordered_ids:
        return {}
    rows = list(
        session.scalars(
            select(InterviewRow)
            .where(InterviewRow.org_id == org_id, InterviewRow.id.in_(ordered_ids))
            .order_by(InterviewRow.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    if [row.id for row in rows] != ordered_ids:
        _raise_writer_interview_context_changed()
    return {row.id: row for row in rows}


def _lock_and_validate_writer_voice_scopes(
    session: Session, *, org_id: int, interviews: Sequence[InterviewRow]
) -> None:
    """Lock every source study by primary key and validate exact approval.

    Locking the complete set in database-id order prevents opposite Writer
    context orders from deadlocking. The caller keeps this transaction open
    across provider egress so a study edit or approval revocation cannot
    commit halfway through disclosure.
    """
    references: dict[int, tuple[str, str]] = {}
    for interview in interviews:
        if interview.org_id != org_id:
            _raise_writer_interview_context_changed()
        reference = _writer_interview_voice_scope_reference(interview)
        if reference is not None:
            references[interview.id] = reference
    if not references:
        return
    study_public_ids = sorted({reference[0] for reference in references.values()})
    studies = list(
        session.scalars(
            select(VoiceStudyRow)
            .where(
                VoiceStudyRow.org_id == org_id,
                VoiceStudyRow.public_id.in_(study_public_ids),
            )
            .order_by(VoiceStudyRow.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    studies_by_public_id = {study.public_id: study for study in studies}
    if set(studies_by_public_id) != set(study_public_ids):
        _raise_writer_interview_processing_scope_required()
    for interview in sorted(interviews, key=lambda row: row.id):
        reference = references.get(interview.id)
        if reference is None:
            continue
        study_public_id, approved_revision = reference
        study = studies_by_public_id[study_public_id]
        current_revision = str(
            (study.participant_information or {}).get("dpia_public_scope_token") or ""
        )
        if not approved_revision or approved_revision != current_revision:
            _raise_writer_interview_processing_scope_required()
        ready = (
            voice_study_spoken_processing_ready(study)
            if _voice_model_requires_spoken_processing(interview.model)
            else voice_study_participation_ready(study)
        )
        if not ready:
            _raise_writer_interview_processing_scope_required()

"""Writing service: sources routes (12 operations under /writer)."""

import base64
import binascii
import contextlib
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.pdf import PdfTextExtractor
from sixsentences_server.acquisition.store import LocalDocumentStore
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.agent_turns import _lock_specialist_chat_resource
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.documents import _capture_year
from sixsentences_server.api.shared.entitlements import _require_capability, _require_storage
from sixsentences_server.api.shared.studies import _owned_interview, _owned_survey
from sixsentences_server.api.shared.writer import (
    _owned_writer_doc,
    _source_bibliography,
    _writer_sources,
    _writer_works,
)
from sixsentences_server.api.writing.helpers import (
    _lock_and_validate_writer_voice_scopes,
    _lock_writer_interview_rows,
    _writer_citation_rows,
    _writer_sources_dir,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    AnalysisRecipeRow,
    BrowserCapturedPaperMetadataRow,
    DatasetVersionRow,
    DocumentRow,
    InterviewRow,
    ResearchDatasetRow,
    SurveyResponseRow,
    SurveyRow,
    WorkRow,
    WriterDocumentRow,
    WriterInterviewContextRow,
    WriterSourceRow,
    WriterSurveyContextRow,
    db_session,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.reporting.exports import to_bibtex
from sixsentences_server.writer.intelligence import render_analysis_latex
from sixsentences_server.writer.sources import (
    SourceImportError,
    import_reference_file,
    make_bibtex,
    pdf_source,
)


class WriterInterviewContextItem(BaseModel):
    interview_id: str = Field(min_length=1, max_length=40)
    mode: str = Field(default="analysis", pattern="^(analysis|transcript)$")
    include_methodology: bool = False


class WriterInterviewContextsSet(BaseModel):
    sources: list[WriterInterviewContextItem] = Field(default=[], max_length=12)


class WriterSurveyContextItem(BaseModel):
    survey_id: str = Field(min_length=1, max_length=40)
    mode: str = Field(default="summary", pattern="^(summary|responses)$")


class WriterSurveyContextsSet(BaseModel):
    sources: list[WriterSurveyContextItem] = Field(default=[], max_length=12)


class WriterSourceImport(BaseModel):
    filename: str = Field(min_length=1, max_length=300)
    content_base64: str = Field(min_length=1, max_length=28000000)
    title: str = Field(default="", max_length=500)
    authors: list[str] = Field(default=[], max_length=30)
    year: int | None = Field(default=None, ge=1000, le=3000)
    doi: str = Field(default="", max_length=200)


class WriterLibrarySourcesImport(BaseModel):
    document_ids: list[int] = Field(min_length=1, max_length=100)


class WriterSourcePatch(BaseModel):
    title: str | None = Field(default=None, max_length=500)
    authors: list[str] | None = Field(default=None, max_length=30)
    year: int | None = Field(default=None, ge=1000, le=3000)
    doi: str | None = Field(default=None, max_length=200)


def _source_json(row: WriterSourceRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "source_document_id": row.source_document_id,
        "filename": row.filename,
        "title": row.title,
        "authors": list(row.authors or []),
        "year": row.year,
        "doi": row.doi,
        "cite_key": row.cite_key,
        "readable": bool(row.text_content),
        "byte_size": row.byte_size,
        "created_at": row.created_at.isoformat(),
    }


def _writer_interview_catalog(
    session: Session, doc: WriterDocumentRow, ctx: AuthContext
) -> dict[str, Any]:
    links = {
        row.interview_id: row
        for row in session.scalars(
            select(WriterInterviewContextRow).where(
                WriterInterviewContextRow.document_id == doc.id,
                WriterInterviewContextRow.org_id == ctx.org_id,
            )
        ).all()
    }
    interviews = list(
        session.scalars(
            select(InterviewRow)
            .where(InterviewRow.org_id == ctx.org_id)
            .order_by(InterviewRow.updated_at.desc())
        ).all()
    )
    items = [
        {
            "interview_id": interview.public_id,
            "project_id": interview.project_id,
            "title": interview.title,
            "kind": interview.kind,
            "status": interview.status,
            "duration_ms": interview.duration_ms,
            "segment_count": int((interview.config or {}).get("segment_count", 0)),
            "analysis_ready": bool(interview.analysis),
            "mode": links[interview.id].mode if interview.id in links else None,
            "include_methodology": links[interview.id].include_methodology
            if interview.id in links
            else False,
            "methodology_ready": bool(
                interview.guide or interview.duration_ms or interview.speakers or interview.config
            ),
            "linked": interview.id in links,
            "project_match": bool(
                doc.project_id is not None and interview.project_id == doc.project_id
            ),
            "updated_at": interview.updated_at.isoformat(),
        }
        for interview in interviews
    ]
    items.sort(
        key=lambda item: (
            not bool(item["linked"]),
            not bool(item["project_match"]),
            str(item["title"]).casefold(),
        )
    )
    return {
        "items": items,
        "linked_count": len(links),
        "analysis_count": sum(row.mode == "analysis" for row in links.values()),
        "transcript_count": sum(row.mode == "transcript" for row in links.values()),
        "methodology_count": sum(row.include_methodology for row in links.values()),
    }


def _writer_survey_catalog(
    session: Session, doc: WriterDocumentRow, ctx: AuthContext
) -> dict[str, Any]:
    links = {
        row.survey_id: row
        for row in session.scalars(
            select(WriterSurveyContextRow).where(
                WriterSurveyContextRow.document_id == doc.id,
                WriterSurveyContextRow.org_id == ctx.org_id,
            )
        ).all()
    }
    surveys = list(
        session.scalars(
            select(SurveyRow)
            .where(SurveyRow.org_id == ctx.org_id)
            .order_by(SurveyRow.updated_at.desc())
        ).all()
    )
    response_counts = {
        int(survey_id): int(count)
        for survey_id, count in session.execute(
            select(SurveyResponseRow.survey_id, func.count(SurveyResponseRow.id))
            .where(SurveyResponseRow.org_id == ctx.org_id)
            .group_by(SurveyResponseRow.survey_id)
        ).all()
    }
    items = [
        {
            "survey_id": survey.public_id,
            "project_id": survey.project_id,
            "title": survey.title,
            "description": survey.description,
            "status": survey.status,
            "question_count": len(survey.questions or []),
            "response_count": response_counts.get(survey.id, 0),
            "mode": links[survey.id].mode if survey.id in links else None,
            "linked": survey.id in links,
            "project_match": bool(
                doc.project_id is not None and survey.project_id == doc.project_id
            ),
            "updated_at": survey.updated_at.isoformat(),
        }
        for survey in surveys
    ]
    items.sort(
        key=lambda item: (
            not bool(item["linked"]),
            not bool(item["project_match"]),
            str(item["title"]).casefold(),
        )
    )
    return {
        "items": items,
        "linked_count": len(links),
        "summary_count": sum(row.mode == "summary" for row in links.values()),
        "responses_count": sum(row.mode == "responses" for row in links.values()),
    }


def _unique_source_key(base: str, used: set[str]) -> str:
    key, suffix = (base, 2)
    while key in used:
        key = f"{base}{suffix}"
        suffix += 1
    used.add(key)
    return key


def build_router(ctx: AppContext) -> APIRouter:
    """Register the sources routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/writer/{doc_id}/interview-contexts")
    def writer_interview_contexts(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """List every interview the author may link and its current access mode."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            return _writer_interview_catalog(session, doc, ctx)

    @router.put("/writer/{doc_id}/interview-contexts")
    def set_writer_interview_contexts(
        doc_id: str,
        body: WriterInterviewContextsSet,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Atomically replace a manuscript's interview evidence selection."""
        requested: dict[int, tuple[str, bool]] = {}
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            _lock_specialist_chat_resource(session, doc)
            seen_public_ids: set[str] = set()
            requested_rows: list[tuple[InterviewRow, WriterInterviewContextItem]] = []
            for source in body.sources:
                if source.interview_id in seen_public_ids:
                    raise HTTPException(422, "each interview can only be linked once")
                seen_public_ids.add(source.interview_id)
                interview = _owned_interview(session, source.interview_id, ctx)
                requested_rows.append((interview, source))
            existing = {
                row.interview_id: row
                for row in session.scalars(
                    select(WriterInterviewContextRow)
                    .where(
                        WriterInterviewContextRow.document_id == doc.id,
                        WriterInterviewContextRow.org_id == ctx.org_id,
                    )
                    .order_by(WriterInterviewContextRow.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).all()
            }
            interviews_by_id = _lock_writer_interview_rows(
                session,
                org_id=ctx.org_id,
                interview_ids=[interview.id for interview, _source in requested_rows],
            )
            _lock_and_validate_writer_voice_scopes(
                session, org_id=ctx.org_id, interviews=list(interviews_by_id.values())
            )
            for original_interview, source in requested_rows:
                interview = interviews_by_id[original_interview.id]
                if interview.id in requested:
                    raise HTTPException(422, "each interview can only be linked once")
                if interview.status != "ready":
                    raise HTTPException(
                        409, f"{interview.title} is not ready to use in a manuscript"
                    )
                if not interview.analysis:
                    raise HTTPException(
                        409, f"{interview.title} does not have a completed analysis"
                    )
                requested[interview.id] = (source.mode, source.include_methodology)
            for interview_id, row in existing.items():
                if interview_id not in requested:
                    session.delete(row)
            for interview_id, (mode, include_methodology) in requested.items():
                if interview_id in existing:
                    existing[interview_id].mode = mode
                    existing[interview_id].include_methodology = include_methodology
                else:
                    session.add(
                        WriterInterviewContextRow(
                            org_id=ctx.org_id,
                            document_id=doc.id,
                            interview_id=interview_id,
                            mode=mode,
                            include_methodology=include_methodology,
                        )
                    )
            session.flush()
            return _writer_interview_catalog(session, doc, ctx)

    @router.get("/writer/{doc_id}/survey-contexts")
    def writer_survey_contexts(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """List surveys available as structured primary research evidence."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            return _writer_survey_catalog(session, doc, ctx)

    @router.put("/writer/{doc_id}/survey-contexts")
    def set_writer_survey_contexts(
        doc_id: str,
        body: WriterSurveyContextsSet,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Atomically replace a manuscript's linked survey evidence."""
        requested: dict[int, str] = {}
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            seen_public_ids: set[str] = set()
            for source in body.sources:
                if source.survey_id in seen_public_ids:
                    raise HTTPException(422, "each survey can only be linked once")
                seen_public_ids.add(source.survey_id)
                survey = _owned_survey(session, source.survey_id, ctx)
                requested[survey.id] = source.mode
            existing = {
                row.survey_id: row
                for row in session.scalars(
                    select(WriterSurveyContextRow).where(
                        WriterSurveyContextRow.document_id == doc.id,
                        WriterSurveyContextRow.org_id == ctx.org_id,
                    )
                ).all()
            }
            for survey_id, row in existing.items():
                if survey_id not in requested:
                    session.delete(row)
            for survey_id, mode in requested.items():
                if survey_id in existing:
                    existing[survey_id].mode = mode
                else:
                    session.add(
                        WriterSurveyContextRow(
                            org_id=ctx.org_id,
                            document_id=doc.id,
                            survey_id=survey_id,
                            mode=mode,
                        )
                    )
            session.flush()
            return _writer_survey_catalog(session, doc, ctx)

    @router.get("/writer/{doc_id}/sources")
    def writer_sources(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            return [_source_json(row) for row in _writer_sources(session, doc.id)]

    @router.post("/writer/{doc_id}/sources", status_code=201)
    def import_writer_sources(
        doc_id: str,
        body: WriterSourceImport,
        ctx: AuthContext = Depends(require_session),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
        safe = Path(body.filename).name
        try:
            blob = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "invalid base64 payload") from exc
        if len(blob) > 20000000:
            raise HTTPException(422, "source files are limited to 20 MB")
        try:
            if safe.lower().endswith(".pdf"):
                extracted = PdfTextExtractor().extract(blob, "application/pdf")
                imported = [
                    pdf_source(
                        safe,
                        extracted.text,
                        {
                            "title": body.title,
                            "authors": body.authors,
                            "year": body.year,
                            "doi": body.doi,
                        },
                    )
                ]
            else:
                imported = import_reference_file(safe, blob)
        except SourceImportError as exc:
            raise HTTPException(422, str(exc)) from exc
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            is_pdf = safe.lower().endswith(".pdf")
            if is_pdf:
                _require_storage(session, ctx, len(blob))
            used = {row.cite_key for row in _writer_sources(session, doc.id)}
            used.update(
                row["key"]
                for row in _writer_citation_rows(
                    _writer_works(session, ctx, list(doc.run_ids or []))
                )
            )
            rows: list[WriterSourceRow] = []
            for item in imported:
                key = _unique_source_key(item.cite_key, used)
                row = WriterSourceRow(
                    org_id=ctx.org_id,
                    document_id=doc.id,
                    filename=safe,
                    title=item.title,
                    authors=item.authors,
                    year=item.year,
                    doi=item.doi,
                    cite_key=key,
                    bibtex=make_bibtex(
                        cite_key=key,
                        title=item.title,
                        authors=item.authors,
                        year=item.year,
                        doi=item.doi,
                    ),
                    text_content=item.text_content or None,
                    byte_size=len(blob) if is_pdf and len(imported) == 1 else 0,
                )
                session.add(row)
                rows.append(row)
            session.flush()
            resolved_id = doc.id
            payload = [_source_json(row) for row in rows]
        if safe.lower().endswith(".pdf"):
            (_writer_sources_dir(resolved_id) / f"{rows[0].id}-{safe}").write_bytes(blob)
        return payload

    @router.post("/writer/{doc_id}/sources/library", status_code=201)
    def import_library_sources(
        doc_id: str,
        body: WriterLibrarySourcesImport,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Attach stored Library papers to a manuscript as citable sources.

        The source keeps a bounded text snapshot and exact citation metadata,
        so later Library cleanup cannot silently remove evidence from a
        manuscript. The content-addressed PDF is not copied a second time.
        """
        requested_ids = list(dict.fromkeys(body.document_ids))
        with db_session() as session:
            manuscript = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
            documents = list(
                session.scalars(
                    select(DocumentRow).where(
                        DocumentRow.id.in_(requested_ids),
                        DocumentRow.org_id == ctx.org_id,
                        or_(
                            and_(
                                DocumentRow.checksum.is_not(None),
                                DocumentRow.storage_path.is_not(None),
                            ),
                            and_(
                                DocumentRow.source == "browser_capture",
                                DocumentRow.status == "not_retrieved",
                                DocumentRow.url.is_not(None),
                            ),
                        ),
                    )
                ).all()
            )
            documents_by_id = {document.id: document for document in documents}
            missing = [
                document_id for document_id in requested_ids if document_id not in documents_by_id
            ]
            if missing:
                raise HTTPException(404, "one or more Library papers were not found")
            existing = _writer_sources(session, manuscript.id)
            existing_document_ids = {
                source.source_document_id
                for source in existing
                if source.source_document_id is not None
            }
            linked_checksums = set(
                session.scalars(
                    select(DocumentRow.checksum).where(
                        DocumentRow.id.in_(existing_document_ids),
                        DocumentRow.org_id == ctx.org_id,
                        DocumentRow.checksum.is_not(None),
                    )
                ).all()
            )
            used_keys = {source.cite_key for source in existing}
            works = {
                work.id: work
                for work in session.scalars(
                    select(WorkRow).where(
                        WorkRow.id.in_([document.work_id for document in documents])
                    )
                ).all()
            }
            capture_metadata = {
                row.document_id: row
                for row in session.scalars(
                    select(BrowserCapturedPaperMetadataRow).where(
                        BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                        BrowserCapturedPaperMetadataRow.document_id.in_(requested_ids),
                    )
                ).all()
            }
            store = LocalDocumentStore(get_settings().documents_dir)
            created: list[WriterSourceRow] = []
            skipped: list[int] = []
            for document_id in requested_ids:
                document = documents_by_id[document_id]
                if document.id in existing_document_ids or document.checksum in linked_checksums:
                    skipped.append(document.id)
                    continue
                work = works.get(document.work_id)
                captured = capture_metadata.get(document.id)
                title = (
                    captured.title
                    if captured is not None and captured.title
                    else (work.title if work is not None else "") or document.work_id
                )
                if captured is not None:
                    authors = [
                        str(author).strip()
                        for author in captured.authors or []
                        if str(author).strip()
                    ]
                    year = _capture_year(
                        captured.published_at, work.year if work is not None else None
                    )
                    doi = captured.doi or ""
                else:
                    payload = dict(work.payload or {}) if work is not None else {}
                    authors = [
                        str(author).strip()
                        for author in payload.get("authors") or []
                        if str(author).strip()
                    ]
                    year = work.year if work is not None else None
                    doi = work.doi or "" if work is not None else ""
                text = store.get_text(document.checksum) or "" if document.checksum else ""
                if not text and document.checksum:
                    blob = store.get(document.checksum)
                    if blob is not None:
                        with contextlib.suppress(Exception):
                            text = (
                                PdfTextExtractor()
                                .extract(blob, document.content_type or "application/pdf")
                                .text
                            )
                source_filename = (
                    f"library-{document.id}.pdf"
                    if document.checksum and document.storage_path
                    else f"library-{document.id}.url"
                )
                imported = pdf_source(
                    source_filename,
                    text,
                    {"title": title, "authors": authors, "year": year, "doi": doi},
                )
                key = _unique_source_key(imported.cite_key, used_keys)
                row = WriterSourceRow(
                    org_id=ctx.org_id,
                    document_id=manuscript.id,
                    source_document_id=document.id,
                    filename=source_filename,
                    title=imported.title,
                    authors=imported.authors,
                    year=imported.year,
                    doi=imported.doi,
                    cite_key=key,
                    bibtex=make_bibtex(
                        cite_key=key,
                        title=imported.title,
                        authors=imported.authors,
                        year=imported.year,
                        doi=imported.doi,
                    ),
                    text_content=imported.text_content or None,
                    byte_size=0,
                )
                session.add(row)
                created.append(row)
                if document.checksum:
                    linked_checksums.add(document.checksum)
            session.flush()
            return {
                "created": len(created),
                "skipped": len(skipped),
                "sources": [_source_json(row) for row in created],
            }

    @router.patch("/writer/{doc_id}/sources/{source_id}")
    def patch_writer_source(
        doc_id: str,
        source_id: int,
        body: WriterSourcePatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            row = session.get(WriterSourceRow, source_id)
            if row is None or row.document_id != doc.id:
                raise HTTPException(404, "source not found")
            if body.title is not None:
                row.title = body.title.strip() or "Untitled source"
            if body.authors is not None:
                row.authors = [author.strip() for author in body.authors if author.strip()]
            if "year" in body.model_fields_set:
                row.year = body.year
            if body.doi is not None:
                row.doi = body.doi.strip()
            row.bibtex = make_bibtex(
                cite_key=row.cite_key,
                title=row.title,
                authors=list(row.authors or []),
                year=row.year,
                doi=row.doi,
            )
            session.flush()
            return _source_json(row)

    @router.delete("/writer/{doc_id}/sources/{source_id}")
    def delete_writer_source(
        doc_id: str, source_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            row = session.get(WriterSourceRow, source_id)
            if row is None or row.document_id != doc.id:
                raise HTTPException(404, "source not found")
            resolved_id, filename = (doc.id, row.filename)
            session.delete(row)
        for path in _writer_sources_dir(resolved_id).glob(f"{source_id}-{filename}"):
            path.unlink(missing_ok=True)
        return {"ok": True}

    @router.get("/writer/{doc_id}/citations")
    def writer_citations(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        """Cite-picker data: the linked runs' includes with the exact BibTeX
        keys the generated references.bib uses."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            works = _writer_works(session, ctx, list(doc.run_ids or []))
            sources = _writer_sources(session, doc.id)
            source_rows = [
                {
                    "key": row.cite_key,
                    "title": row.title,
                    "authors": list(row.authors or []),
                    "year": row.year,
                    "venue": "Uploaded source",
                    "owned": True,
                }
                for row in sources
            ]
        return [*_writer_citation_rows(works), *source_rows]

    @router.get("/writer/{doc_id}/references.bib")
    def writer_references(doc_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            works = _writer_works(session, ctx, list(doc.run_ids or []))
            sources = _writer_sources(session, doc.id)
        return Response(
            content=to_bibtex(works) + _source_bibliography(sources),
            media_type="application/x-bibtex",
            headers={"Content-Disposition": 'attachment; filename="references.bib"'},
        )

    @router.get("/writer/{doc_id}/research-objects")
    def writer_research_objects(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        """Expose project analyses as version-pinned, refreshable LaTeX blocks."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            linked_dataset_ids = (
                session.scalars(
                    select(ResearchDatasetRow.id).where(
                        ResearchDatasetRow.org_id == ctx.org_id,
                        ResearchDatasetRow.public_id.in_(list(doc.dataset_ids or [])),
                    )
                ).all()
                if doc.dataset_ids
                else []
            )
            conditions = []
            if doc.project_id is not None:
                conditions.append(AnalysisRecipeRow.project_id == doc.project_id)
            if linked_dataset_ids:
                conditions.append(AnalysisRecipeRow.dataset_id.in_(linked_dataset_ids))
            if not conditions:
                return []
            rows = session.scalars(
                select(AnalysisRecipeRow)
                .where(or_(*conditions), AnalysisRecipeRow.org_id == ctx.org_id)
                .order_by(AnalysisRecipeRow.updated_at.desc())
            ).all()
            payload: list[dict[str, Any]] = []
            for row in rows:
                latest = session.scalar(
                    select(func.max(DatasetVersionRow.version)).where(
                        DatasetVersionRow.dataset_id == row.dataset_id
                    )
                )
                item = {
                    "id": row.id,
                    "public_id": row.public_id,
                    "name": row.name,
                    "kind": row.kind,
                    "dataset_id": row.dataset_id,
                    "dataset_version": row.dataset_version,
                    "latest_dataset_version": int(latest or row.dataset_version),
                    "result": dict(row.result or {}),
                    "status": row.status,
                }
                item["latex"] = render_analysis_latex(item)
                payload.append(item)
            return payload

    return router

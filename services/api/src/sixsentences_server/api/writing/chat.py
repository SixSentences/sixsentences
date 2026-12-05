"""Writing service: chat routes (4 operations under /writer)."""

import hashlib
import json
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.pdf import extract_page_text_range
from sixsentences_server.agent.actions import bind_workspace_actions
from sixsentences_server.agent.events import (
    current_agent_cancel_check,
    emit_agent_event,
    safe_event_value,
)
from sixsentences_server.agent.ledger import (
    agent_turn_action_id,
    current_agent_turn_row_id,
    fence_agent_turn,
)
from sixsentences_server.agent.runtime import review_execution_results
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
from sixsentences_server.api.shared.entitlements import _http_402
from sixsentences_server.api.shared.http import _last_sse_event_id, _log_identifier
from sixsentences_server.api.shared.models import _resolve_chat_model_for, _scoped_action_pool
from sixsentences_server.api.shared.studies import (
    _interview_segment_dicts,
    _voice_model_requires_spoken_processing,
)
from sixsentences_server.api.shared.writer import (
    _owned_writer_doc,
    _source_bibliography,
    _writer_assets_dir,
    _writer_project_files,
    _writer_sources,
    _writer_works,
)
from sixsentences_server.api.writing.helpers import (
    _lock_and_validate_writer_voice_scopes,
    _lock_writer_interview_rows,
    _raise_writer_interview_context_changed,
    _raise_writer_interview_processing_scope_required,
    _writer_citation_rows,
    _writer_interview_voice_scope_reference,
    _writer_pdf_path,
    _writer_synctex_path,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.context_history import load_context_rows
from sixsentences_server.core.db import (
    InterviewRow,
    InterviewSegmentRow,
    Org,
    ResearchDatasetRow,
    SurveyResponseRow,
    SurveyRow,
    WriterAssetRow,
    WriterDocumentRow,
    WriterInterviewContextRow,
    WriterMessageRow,
    WriterSourceRow,
    WriterSurveyContextRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    agent_tool_cost,
    begin_ai_action,
    charge_credits,
    check_can_ask,
    check_capability,
    question_cost,
    question_settlement_cost,
)
from sixsentences_server.core.models import WorkRecord
from sixsentences_server.core.plans import Capability
from sixsentences_server.llm.base import LLMCancelledError, LLMConfigError
from sixsentences_server.reporting.exports import to_bibtex
from sixsentences_server.research_data import dataset_context
from sixsentences_server.surveys.service import survey_summary
from sixsentences_server.writer.assistant import (
    is_local_writer_edit_request,
    local_writer_project_context_chars,
    run_assistant_turn,
    writer_selection_prompt,
)
from sixsentences_server.writer.context_scope import resolve_writer_evidence_scope
from sixsentences_server.writer.interview_context import prepare_interview_evidence
from sixsentences_server.writer.project_import import LatexProjectImportError, safe_project_path
from sixsentences_server.writer.selection import (
    WRITER_SELECTION_MAX_CHARACTERS,
    WRITER_SELECTION_MAX_PAGE,
    WRITER_SELECTION_MAX_PAGE_SPAN,
    WRITER_SELECTION_MAX_SEGMENTS,
    WRITER_SELECTION_MIN_CHARACTERS,
    pdf_selection_matches_text,
    source_region_matches_pdf_quote,
)
from sixsentences_server.writer.service import (
    SynctexUnavailableError,
    compile_document,
    parse_errors,
    synctex_inverse,
)
from sixsentences_server.writer.survey_context import prepare_survey_evidence


class WriterPdfSelectionSegment(BaseModel):
    """One browser selection range and the PDF pages it crosses."""

    model_config = ConfigDict(extra="forbid")
    quote: str = Field(min_length=1, max_length=WRITER_SELECTION_MAX_CHARACTERS)
    page: int = Field(ge=1, le=WRITER_SELECTION_MAX_PAGE)
    page_end: int | None = Field(default=None, ge=1, le=WRITER_SELECTION_MAX_PAGE)

    @field_validator("quote")
    @classmethod
    def _nonblank_quote(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("selection segment quote must not be blank")
        return value

    @model_validator(mode="after")
    def _ordered_pages(self) -> "WriterPdfSelectionSegment":
        if self.page_end is not None and self.page_end < self.page:
            raise ValueError("selection segment page_end must not precede page")
        if (self.page_end or self.page) - self.page + 1 > WRITER_SELECTION_MAX_PAGE_SPAN:
            raise ValueError("selection segment crosses too many pages")
        return self


class WriterChatSelection(BaseModel):
    """Complete, bounded provenance for source and compiled-PDF selections."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["pdf", "source"]
    quote: str = Field(
        min_length=WRITER_SELECTION_MIN_CHARACTERS,
        max_length=WRITER_SELECTION_MAX_CHARACTERS,
    )
    page: int | None = Field(default=None, ge=1, le=WRITER_SELECTION_MAX_PAGE)
    page_end: int | None = Field(default=None, ge=1, le=WRITER_SELECTION_MAX_PAGE)
    segments: list[WriterPdfSelectionSegment] = Field(
        default_factory=list, max_length=WRITER_SELECTION_MAX_SEGMENTS
    )
    line: int | None = Field(default=None, ge=1, le=10000000)
    line_end: int | None = Field(default=None, ge=1, le=10000000)
    path: str | None = Field(default=None, min_length=1, max_length=300)
    pdf_x: float | None = Field(default=None, ge=0, le=100000)
    pdf_y: float | None = Field(default=None, ge=0, le=100000)

    @field_validator("quote")
    @classmethod
    def _nonblank_selection(cls, value: str) -> str:
        if len(value.strip()) < WRITER_SELECTION_MIN_CHARACTERS:
            raise ValueError("selection quote is too short")
        return value

    @field_validator("path")
    @classmethod
    def _safe_selection_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return safe_project_path(value)
        except LatexProjectImportError as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="after")
    def _consistent_provenance(self) -> "WriterChatSelection":
        if self.kind == "source":
            if self.line is None or self.path is None:
                raise ValueError("source selections require path and line")
            if self.line_end is not None and self.line_end < self.line:
                raise ValueError("selection line_end must not precede line")
            if (
                any(
                    value is not None
                    for value in (self.page, self.page_end, self.pdf_x, self.pdf_y)
                )
                or self.segments
            ):
                raise ValueError("source selections cannot contain PDF provenance")
            return self
        if self.page is None:
            raise ValueError("PDF selections require a page")
        if self.page_end is not None and self.page_end < self.page:
            raise ValueError("selection page_end must not precede page")
        if (self.page_end or self.page) - self.page + 1 > WRITER_SELECTION_MAX_PAGE_SPAN:
            raise ValueError("selection crosses too many pages")
        if any(value is not None for value in (self.line, self.line_end, self.path)):
            raise ValueError("PDF selections cannot contain source-selection fields")
        if (self.pdf_x is None) != (self.pdf_y is None):
            raise ValueError("PDF position provenance requires both pdf_x and pdf_y")
        if self.segments:
            combined = "\n\n".join(segment.quote for segment in self.segments)
            if combined != self.quote:
                raise ValueError("PDF selection segments must concatenate exactly to quote")
            if any(
                (
                    current.page < previous.page
                    for previous, current in zip(self.segments, self.segments[1:], strict=False)
                )
            ):
                raise ValueError("PDF selection segments must follow document page order")
            first_page = min(segment.page for segment in self.segments)
            last_page = max(segment.page_end or segment.page for segment in self.segments)
            if first_page != self.page or last_page != (self.page_end or self.page):
                raise ValueError("PDF selection segment pages must match the outer page range")
        return self


class WriterChatRequest(SpecialistTurnRequest):
    message: str = Field(min_length=1, max_length=4000)
    selection: WriterChatSelection | None = None
    model: str = Field(default="auto", max_length=60)
    active_path: str = Field(default="main.tex", min_length=1, max_length=300)


def _verified_writer_chat_selection(
    selection: WriterChatSelection | None,
    *,
    project_files: Mapping[str, str],
    pdf_path: Path,
    synctex_path: Path,
    compiled_pdf_current: bool,
) -> dict[str, Any] | None:
    """Bind a typed selection to the current manuscript artifacts."""
    if selection is None:
        return None
    payload = selection.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    if selection.kind == "source":
        assert selection.path is not None and selection.line is not None
        source = project_files.get(selection.path)
        if source is None:
            raise HTTPException(422, "selected Writer source file no longer exists")
        line_start = 0
        for _ in range(selection.line - 1):
            newline = source.find("\n", line_start)
            if newline < 0:
                line_start = -1
                break
            line_start = newline + 1
        next_newline = source.find("\n", line_start) if line_start >= 0 else -1
        line_stop = len(source) if next_newline < 0 else next_newline
        quote_search_stop = min(len(source), line_stop + len(selection.quote))
        quote_start = (
            source.find(selection.quote, line_start, quote_search_stop) if line_start >= 0 else -1
        )
        if line_start < 0 or quote_start < line_start or quote_start > line_stop:
            raise HTTPException(
                422, "selected source text no longer matches the reported file and line"
            )
        expected_line_end = selection.line + selection.quote.count("\n")
        if selection.line_end is not None and selection.line_end != expected_line_end:
            raise HTTPException(422, "selected source line range does not match its text")
        payload["line_end"] = expected_line_end
        return payload
    assert selection.page is not None
    if not compiled_pdf_current:
        raise HTTPException(409, "compile the current manuscript before discussing its PDF")
    if not pdf_path.exists():
        raise HTTPException(409, "compile the manuscript before discussing a PDF passage")
    pdf = pdf_path.read_bytes()
    end_page = selection.page_end or selection.page
    page_texts = extract_page_text_range(
        pdf, selection.page, end_page, max_span=WRITER_SELECTION_MAX_PAGE_SPAN
    )
    if page_texts is None:
        raise HTTPException(422, "selected PDF page range is outside the compiled manuscript")
    if selection.segments:
        for segment in selection.segments:
            segment_end = segment.page_end or segment.page
            relative_start = segment.page - selection.page
            relative_end = segment_end - selection.page + 1
            segment_text = "\n".join(page_texts[relative_start:relative_end])
            if not pdf_selection_matches_text(segment.quote, segment_text):
                raise HTTPException(
                    422, "selected PDF text could not be verified on its reported pages"
                )
    elif not pdf_selection_matches_text(selection.quote, "\n".join(page_texts)):
        raise HTTPException(422, "selected PDF text could not be verified on its reported pages")
    if selection.pdf_x is not None and selection.pdf_y is not None and synctex_path.exists():
        try:
            mapped = synctex_inverse(
                pdf=pdf,
                synctex=synctex_path.read_bytes(),
                page=selection.page,
                x=selection.pdf_x,
                y=selection.pdf_y,
            )
        except SynctexUnavailableError:
            mapped = None
        if mapped:
            raw_path = str(mapped.get("path") or "").replace("\\", "/")
            source_path = next(
                (
                    path
                    for path in sorted(project_files, key=len, reverse=True)
                    if raw_path == path or raw_path.endswith(f"/{path}")
                ),
                None,
            )
            source_line = int(mapped.get("line") or 0)
            if (
                source_path is not None
                and 1 <= source_line <= max(1, len(project_files[source_path].splitlines()))
                and source_region_matches_pdf_quote(
                    project_files[source_path], source_line, selection.quote
                )
            ):
                payload["source_path"] = source_path
                payload["source_line"] = source_line
    return payload


@dataclass(frozen=True)
class _WriterInterviewEgressReceipt:
    """Immutable authorization and content receipt for one linked interview."""

    interview_id: int
    mode: str
    include_methodology: bool
    transcript_revision: int
    material_fingerprint: str
    study_public_id: str
    study_scope_revision: str
    requires_spoken_processing: bool


def _writer_interview_evidence(
    session: Session, doc: WriterDocumentRow, ctx: AuthContext, query: str
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    tuple[_WriterInterviewEgressReceipt, ...],
]:
    links = list(
        session.scalars(
            select(WriterInterviewContextRow)
            .where(
                WriterInterviewContextRow.document_id == doc.id,
                WriterInterviewContextRow.org_id == ctx.org_id,
            )
            .order_by(WriterInterviewContextRow.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    interviews_by_id = _lock_writer_interview_rows(
        session,
        org_id=ctx.org_id,
        interview_ids=[link.interview_id for link in links],
    )
    _lock_and_validate_writer_voice_scopes(
        session, org_id=ctx.org_id, interviews=list(interviews_by_id.values())
    )
    linked: list[dict[str, Any]] = []
    scope_receipts: list[_WriterInterviewEgressReceipt] = []
    for link in links:
        interview = interviews_by_id[link.interview_id]
        if interview.status != "ready" or not interview.analysis:
            _raise_writer_interview_context_changed()
        segments = (
            _interview_segment_dicts(session, interview.id) if link.mode == "transcript" else []
        )
        material = _writer_interview_material(
            interview,
            mode=link.mode,
            include_methodology=link.include_methodology,
            segments=segments,
        )
        linked.append(material)
        scope_receipts.append(
            _writer_interview_egress_receipt(
                interview,
                mode=link.mode,
                include_methodology=link.include_methodology,
                material=material,
            )
        )
    evidence, provenance = prepare_interview_evidence(linked, query=query)
    return (evidence, provenance, tuple(scope_receipts))


def _writer_survey_evidence(
    session: Session, doc: WriterDocumentRow, ctx: AuthContext, query: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    links = session.scalars(
        select(WriterSurveyContextRow)
        .where(
            WriterSurveyContextRow.document_id == doc.id,
            WriterSurveyContextRow.org_id == ctx.org_id,
        )
        .order_by(WriterSurveyContextRow.id)
    ).all()
    linked: list[dict[str, Any]] = []
    for link in links:
        survey = session.get(SurveyRow, link.survey_id)
        if survey is None or survey.org_id != ctx.org_id:
            continue
        summary_rows = list(
            session.scalars(
                select(SurveyResponseRow)
                .where(
                    SurveyResponseRow.survey_id == survey.id,
                    SurveyResponseRow.org_id == ctx.org_id,
                )
                .order_by(SurveyResponseRow.id)
                .limit(50000)
            ).all()
        )
        response_rows = summary_rows[:2000] if link.mode == "responses" else []
        linked.append(
            {
                "survey_id": survey.public_id,
                "title": survey.title,
                "description": survey.description,
                "status": survey.status,
                "questions": list(survey.questions or []),
                "settings": {
                    "collect_identity": bool((survey.settings or {}).get("collect_identity"))
                },
                "mode": link.mode,
                "summary": survey_summary(
                    list(survey.questions or []),
                    [{"answers": row.answers} for row in summary_rows],
                ),
                "responses": [
                    {
                        "response_id": row.public_id,
                        "answers": dict(row.answers or {}),
                        "submitted_at": row.submitted_at.isoformat(),
                    }
                    for row in response_rows
                ],
            }
        )
    return prepare_survey_evidence(linked, query=query)


def writer_chat(
    doc_id: str,
    body: WriterChatRequest,
    ctx: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    """One turn of the editing assistant. Replies may carry find/replace
    EDIT PROPOSALS; nothing touches the document until the author
    applies a proposal in the editor. Each turn contributes to adaptive
    capacity based on the chosen model and prompt size."""
    if current_agent_turn_row_id() is None:
        return _specialist_chat_sync(
            kind="manuscript",
            resource_id=doc_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            worker=lambda: writer_chat(doc_id, body, ctx),
            authorize=lambda session: _owned_writer_doc(session, doc_id, ctx, minimum="editor"),
        )
    request_started = time.perf_counter()
    with db_session() as session:
        _begin_specialist_chat_start(session)
        chat_model = _resolve_chat_model_for(session, ctx, body.model)
        doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
        _lock_specialist_chat_resource(session, doc)
        org = session.get(Org, ctx.org_id)
        assert org is not None
        try:
            check_capability(org, Capability.RESEARCH_STUDIO)
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        compile_errors = (
            parse_errors(doc.compile_log or "") if doc.compile_status == "error" else None
        )
        compile_log = doc.compile_log if doc.compile_status == "error" else None
        project_files = _writer_project_files(session, doc)
        selection = _verified_writer_chat_selection(
            body.selection,
            project_files=project_files,
            pdf_path=_writer_pdf_path(doc.id),
            synctex_path=_writer_synctex_path(doc.id),
            compiled_pdf_current=doc.compile_status == "ok",
        )
        local_edit = is_local_writer_edit_request(
            body.message, selection, has_compile_errors=bool(compile_errors)
        )
        try:
            active_path = safe_project_path(body.active_path)
        except LatexProjectImportError as exc:
            raise HTTPException(422, str(exc)) from exc
        if active_path not in project_files:
            raise HTTPException(404, "active Writer file not found")
        history = [
            {"role": row.role, "content": row.content}
            for row in load_context_rows(
                session,
                WriterMessageRow,
                resource_column=WriterMessageRow.document_id,
                resource_id=doc.id,
                org_id=doc.org_id,
                current_request=body.message,
            )
            if not _is_specialist_terminal_receipt(row)
            and (not _specialist_message_belongs_to_turn(row, body.turn_id))
        ][::-1]
        evidence_scope = resolve_writer_evidence_scope(body.message, history)
        evidence_query = evidence_scope.retrieval_query or body.message
        if local_edit:
            works: list[WorkRecord] = []
            source_rows: list[WriterSourceRow] = []
            citations: list[dict[str, Any]] = []
            asset_names: list[str] = []
            attachments: list[dict[str, Any]] = []
            datasets: list[str] = []
            dataset_profiles: list[dict[str, Any]] = []
            interview_evidence: list[dict[str, Any]] = []
            interview_provenance: list[dict[str, Any]] = []
            interview_scope_receipts: tuple[_WriterInterviewEgressReceipt, ...] = ()
            survey_evidence: list[dict[str, Any]] = []
            survey_provenance: list[dict[str, Any]] = []
        else:
            works = _writer_works(session, ctx, list(doc.run_ids or []))
            source_rows = _writer_sources(session, doc.id)
            citations = [
                *_writer_citation_rows(works),
                *[
                    {"key": row.cite_key, "title": row.title, "year": row.year}
                    for row in source_rows
                ],
            ]
            asset_rows = session.scalars(
                select(WriterAssetRow).where(WriterAssetRow.document_id == doc.id)
            ).all()
            asset_names = [row.filename for row in asset_rows]
            attachments = [
                {
                    "filename": f"{row.filename} (cite as {row.cite_key})",
                    "text": row.text_content,
                }
                for row in source_rows
                if row.text_content
            ]
            dataset_rows = [
                row
                for public_id in (
                    list(doc.dataset_ids or []) if evidence_scope.include_datasets else []
                )
                if (
                    row := session.scalar(
                        select(ResearchDatasetRow).where(
                            ResearchDatasetRow.public_id == public_id,
                            ResearchDatasetRow.org_id == ctx.org_id,
                        )
                    )
                )
                is not None
            ]
            datasets = [
                dataset_context(
                    row.name,
                    row.description,
                    row.provenance,
                    dict(row.profile or {}),
                )
                for row in dataset_rows
            ]
            dataset_profiles = [
                {
                    "name": row.name,
                    "row_count": row.row_count,
                    "profile": dict(row.profile or {}),
                }
                for row in dataset_rows
            ]
            if evidence_scope.include_interviews:
                (
                    interview_evidence,
                    interview_provenance,
                    interview_scope_receipts,
                ) = _writer_interview_evidence(session, doc, ctx, evidence_query)
            else:
                interview_evidence, interview_provenance = ([], [])
                interview_scope_receipts = ()
            if evidence_scope.include_surveys:
                survey_evidence, survey_provenance = _writer_survey_evidence(
                    session, doc, ctx, evidence_query
                )
            else:
                survey_evidence, survey_provenance = ([], [])
        evidence_scope_note = (
            ""
            if local_edit
            else evidence_scope.prompt_note(
                interviews=len(interview_evidence),
                surveys=len(survey_evidence),
                datasets=len(datasets),
            )
        )
        bibliography = to_bibtex(works) + _source_bibliography(source_rows)
        resolved_doc_id = doc.id
        project_context_chars = (
            local_writer_project_context_chars(project_files, active_path, selection)
            if local_edit
            else min(
                sum(min(len(source), 45000) for source in project_files.values()),
                90000,
            )
        )
        writer_input_chars = (
            len(body.message)
            + len(writer_selection_prompt(selection, active_path))
            + project_context_chars
            + sum(min(len(str(item.get("text") or "")), 3000) for item in attachments[:3])
            + sum(min(len(work.abstract or ""), 350) for work in works[:20])
            + sum(len(item) for item in datasets)
            + sum(
                len(str(item.get("analysis_text") or ""))
                + len(str(item.get("methodology_text") or ""))
                + sum(len(str(passage.get("text") or "")) for passage in item.get("passages") or [])
                for item in interview_evidence
            )
            + sum(
                len(str(item.get("instrument_text") or ""))
                + len(str(item.get("summary_text") or ""))
                + sum(
                    len(str(answer.get("value") or ""))
                    for row in item.get("response_rows") or []
                    for answer in row.get("answers") or []
                )
                for item in survey_evidence
            )
            + sum(len(str(item.get("title") or "")) for item in citations[:40])
            + sum(min(len(str(item.get("content") or "")), 2400) for item in history[-16:])
        )
        writer_context_size = min(
            100,
            len(project_files) * 4
            + min(len(works), 20)
            + min(len(attachments), 3) * 5
            + len(datasets) * 4
            + len(interview_evidence) * 4
            + sum(len(item.get("passages") or []) for item in interview_evidence)
            + len(survey_evidence) * 5
            + sum(len(item.get("response_rows") or []) for item in survey_evidence),
        )
        try:
            plan = check_can_ask(
                session,
                org,
                multiplier=chat_model.multiplier,
                input_chars=writer_input_chars,
                context_size=writer_context_size,
            )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        writer_base_credits = question_cost(
            chat_model.multiplier,
            plan=plan,
            input_chars=writer_input_chars,
            context_size=writer_context_size,
        )
        fence_agent_turn(session)
        _ensure_specialist_user_message(
            session,
            kind="manuscript",
            resource_id=doc.public_id,
            org_id=ctx.org_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
        )
        session.flush()
        try:
            action_row = begin_ai_action(
                session,
                org,
                action="writer_chat",
                resource_type="writer",
                resource_id=doc.id,
                reserve_credits=writer_base_credits,
                action_id=agent_turn_action_id(ctx.org_id, body.turn_id),
            )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        action_id = action_row.action_id
    preparation_finished = time.perf_counter()
    model_started = preparation_finished
    assets_dir = _writer_assets_dir(resolved_doc_id)
    candidate_asset_files = {
        name: (assets_dir / name).read_bytes()
        for name in asset_names
        if (assets_dir / name).exists()
    }

    def compile_writer_candidate(edits: list[dict[str, Any]]) -> dict[str, Any]:
        """Compile a validated proposal without mutating the saved project."""
        candidate = dict(project_files)
        for edit in edits:
            path = str(edit["path"])
            candidate[path] = candidate[path].replace(str(edit["find"]), str(edit["replace"]), 1)
        checked = compile_document(
            candidate["main.tex"],
            bibliography,
            command=get_settings().tectonic_cmd,
            files=candidate_asset_files,
            text_files={path: source for path, source in candidate.items() if path != "main.tex"},
            cancel_check=current_agent_cancel_check(),
        )
        return {
            "status": "passed" if checked.ok else "failed",
            "errors": checked.errors,
            "log_tail": checked.log_tail[-1200:],
        }

    try:
        with db_session() as action_session:
            action_org = action_session.get(Org, ctx.org_id)
            assert action_org is not None
            with _scoped_action_pool(
                action_session,
                action_org,
                action="writer_chat",
                resource_type="writer",
                resource_id=resolved_doc_id,
                model_id=chat_model.id,
                action_id=action_id,
                reserve_credits=writer_base_credits,
                settle_reserved_credits=False,
            ) as pool:
                if not pool.has_strong():
                    raise LLMConfigError("no strong model provider configured")
                _fence_writer_interview_provider_egress(
                    action_session,
                    document_id=resolved_doc_id,
                    org_id=ctx.org_id,
                    receipts=interview_scope_receipts,
                )
                turn = run_assistant_turn(
                    pool,
                    project_files=project_files,
                    active_path=active_path,
                    message=body.message,
                    citations=citations,
                    assets=asset_names,
                    works=works,
                    history=history,
                    selection=selection,
                    compile_errors=compile_errors,
                    compile_log=compile_log,
                    attachments=attachments,
                    datasets=datasets,
                    dataset_profiles=dataset_profiles,
                    interview_evidence=interview_evidence,
                    survey_evidence=survey_evidence,
                    evidence_scope_note=evidence_scope_note,
                    response_language=ctx.language,
                    assistant_preferences=ctx.assistant_preferences,
                    candidate_compiler=compile_writer_candidate,
                )
        model_finished = time.perf_counter()
    except LLMCancelledError:
        raise
    except EntitlementError as exc:
        raise _http_402(exc) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logging.getLogger(__name__).exception(
            "writer chat for document %s failed", _log_identifier(doc_id)
        )
        raise HTTPException(502, "the assistant is unavailable right now") from exc
    verification: dict[str, Any] | None = turn.verification
    applicable_edits = [edit for edit in turn.edits if edit.get("applicable")]
    if verification is None and applicable_edits:
        emit_agent_event(
            "tool.started",
            tool="manuscript.compile_candidate",
            label="Compile the proposed manuscript changes",
            detail="Checking the proposed manuscript edits with a full compile.",
            input=safe_event_value(
                {
                    "files": sorted(
                        {str(edit.get("path") or "main.tex") for edit in applicable_edits}
                    ),
                    "edit_count": len(applicable_edits),
                }
            ),
        )
        candidate = dict(project_files)
        for edit in applicable_edits:
            path = str(edit["path"])
            candidate[path] = candidate[path].replace(str(edit["find"]), str(edit["replace"]), 1)
        checked = compile_document(
            candidate["main.tex"],
            bibliography,
            command=get_settings().tectonic_cmd,
            files=candidate_asset_files,
            text_files={path: source for path, source in candidate.items() if path != "main.tex"},
            cancel_check=current_agent_cancel_check(),
        )
        verification = {
            "status": "passed" if checked.ok else "failed",
            "errors": checked.errors,
            "log_tail": checked.log_tail[-1200:],
        }
        emit_agent_event(
            "tool.completed" if checked.ok else "tool.failed",
            tool="manuscript.compile_candidate",
            label="Candidate manuscript compiled"
            if checked.ok
            else "Candidate manuscript needs a LaTeX correction",
            detail="The proposed edits compile successfully and are ready for review."
            if checked.ok
            else "The proposed edits need a LaTeX correction before review.",
            output=safe_event_value(verification),
            result_count=len(checked.errors),
        )
    with db_session() as session:
        doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
        answer = turn.reply
        execution_results = [
            {
                "operation": "edit_source",
                "path": str(edit.get("path") or "main.tex"),
                "applied": False,
                "staged": bool(edit.get("applicable")),
                "applicable": bool(edit.get("applicable")),
                "before": str(edit.get("find") or "")[:4000],
                "after": str(edit.get("replace") or "")[:4000],
            }
            for edit in turn.edits
        ]
        if verification is not None:
            execution_results.append(
                {"operation": "compile_candidate", "applied": False, **verification}
            )
        if turn.visual_request is not None:
            execution_results.append(
                {
                    "operation": "prepare_visual_request",
                    "applied": False,
                    "staged": True,
                    "visual_request": turn.visual_request,
                }
            )
        if execution_results:
            review_org = session.get(Org, ctx.org_id)
            assert review_org is not None
            try:
                with _scoped_action_pool(
                    session,
                    review_org,
                    action="writer_chat_result_review",
                    resource_type="writer",
                    resource_id=doc.id,
                    model_id=chat_model.id,
                    action_id=agent_turn_action_id(ctx.org_id, body.turn_id, "result_review"),
                ) as result_pool:
                    _fence_writer_interview_provider_egress(
                        session,
                        document_id=doc.id,
                        org_id=ctx.org_id,
                        receipts=interview_scope_receipts,
                    )
                    reviewed = review_execution_results(
                        result_pool,
                        workspace="manuscript",
                        request=body.message,
                        initial_answer=answer,
                        executed_results=execution_results,
                        language=ctx.language,
                    )
                answer = reviewed.answer
            except (EntitlementError, LLMConfigError):
                emit_agent_event(
                    "checkpoint.completed",
                    tool="manuscript.inspect_results",
                    label="Manuscript proposal ready",
                    detail="The staged manuscript work and available checks are ready to review.",
                    output=safe_event_value(execution_results),
                    result_count=len(execution_results),
                )
        workspace_actions = bind_workspace_actions(
            turn.workspace_actions,
            project_id=doc.project_id,
            source_type="manuscript",
            source_id=doc.public_id,
            source_title=doc.title,
            source_numeric_id=doc.id,
        )
        fence_agent_turn(session)
        settlement_org = session.get(Org, ctx.org_id)
        assert settlement_org is not None
        charge_credits(
            session,
            settlement_org,
            action="question",
            credits=writer_base_credits,
            model=chat_model.id,
        )
        charge_credits(
            session,
            settlement_org,
            action="agent_tools",
            credits=agent_tool_cost(turn.tools_used, chat_model.multiplier, plan=plan)
            + question_settlement_cost(
                chat_model.multiplier,
                plan=plan,
                input_chars=writer_input_chars,
                requested_context_size=writer_context_size,
                sources_considered=writer_context_size,
                output_chars=len(answer),
            ),
            model=chat_model.id,
        )
        message_row = WriterMessageRow(
            org_id=ctx.org_id,
            document_id=doc.id,
            role="assistant",
            content=answer,
            payload={
                "edits": turn.edits,
                "verification": verification,
                "visual_request": turn.visual_request,
                "workspace_actions": workspace_actions,
                "interview_context": interview_provenance,
                "survey_context": survey_provenance,
            },
        )
        session.add(message_row)
        session.flush()
        result = {
            "id": message_row.id,
            "reply": answer,
            "edits": turn.edits,
            "verification": verification,
            "visual_request": turn.visual_request,
            "workspace_actions": workspace_actions,
            "interview_context": interview_provenance,
            "survey_context": survey_provenance,
        }
    request_finished = time.perf_counter()
    logging.getLogger(__name__).info(
        "writer chat completed document=%s mode=%s preparation_ms=%d model_ms=%d postprocess_ms=%d total_ms=%d input_chars=%d",
        _log_identifier(doc_id),
        "local_edit" if local_edit else "research",
        round((preparation_finished - request_started) * 1000),
        round((model_finished - model_started) * 1000),
        round((request_finished - model_finished) * 1000),
        round((request_finished - request_started) * 1000),
        writer_input_chars,
    )
    return result


def _writer_interview_material(
    interview: InterviewRow,
    *,
    mode: str,
    include_methodology: bool,
    segments: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build the exact persisted interview material eligible for retrieval."""
    return {
        "interview_id": interview.public_id,
        "title": interview.title,
        "mode": mode,
        "include_methodology": include_methodology,
        "kind": interview.kind,
        "language": interview.language,
        "guide": interview.guide,
        "duration_ms": interview.duration_ms,
        "segment_count": int((interview.config or {}).get("segment_count", 0)),
        "analysis": dict(interview.analysis or {}),
        "speakers": dict(interview.speakers or {}),
        "segments": [dict(segment) for segment in segments],
    }


def _writer_interview_material_fingerprint(material: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        dict(material), ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _writer_interview_egress_receipt(
    interview: InterviewRow,
    *,
    mode: str,
    include_methodology: bool,
    material: Mapping[str, Any],
) -> _WriterInterviewEgressReceipt:
    reference = _writer_interview_voice_scope_reference(interview)
    study_public_id, study_scope_revision = reference or ("", "")
    return _WriterInterviewEgressReceipt(
        interview_id=interview.id,
        mode=mode,
        include_methodology=include_methodology,
        transcript_revision=int((interview.config or {}).get("revision", 1)),
        material_fingerprint=_writer_interview_material_fingerprint(material),
        study_public_id=study_public_id,
        study_scope_revision=study_scope_revision,
        requires_spoken_processing=bool(
            reference and _voice_model_requires_spoken_processing(interview.model)
        ),
    )


def _writer_interview_segments(session: Session, *, interview_id: int) -> list[dict[str, Any]]:
    return [
        {
            "idx": row.idx,
            "speaker": row.speaker,
            "start_ms": row.start_ms,
            "end_ms": row.end_ms,
            "text": row.text,
            "edited": row.edited,
        }
        for row in session.scalars(
            select(InterviewSegmentRow)
            .where(InterviewSegmentRow.interview_id == interview_id)
            .order_by(InterviewSegmentRow.idx)
        ).all()
    ]


def _fence_writer_interview_provider_egress(
    session: Session,
    *,
    document_id: int,
    org_id: int,
    receipts: Sequence[_WriterInterviewEgressReceipt],
) -> None:
    """Reauthorize cached Writer interview evidence immediately before egress."""
    if not receipts:
        return
    if (
        any(receipt.study_public_id for receipt in receipts)
        and session.get_bind().dialect.name == "sqlite"
    ):
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    document = session.scalar(
        select(WriterDocumentRow)
        .where(WriterDocumentRow.id == document_id, WriterDocumentRow.org_id == org_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if document is None:
        _raise_writer_interview_context_changed()
    links = list(
        session.scalars(
            select(WriterInterviewContextRow)
            .where(
                WriterInterviewContextRow.document_id == document_id,
                WriterInterviewContextRow.org_id == org_id,
            )
            .order_by(WriterInterviewContextRow.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    expected_links = sorted(
        (receipt.interview_id, receipt.mode, receipt.include_methodology) for receipt in receipts
    )
    current_links = sorted(
        (link.interview_id, link.mode, link.include_methodology) for link in links
    )
    if current_links != expected_links:
        _raise_writer_interview_context_changed()
    interviews_by_id = _lock_writer_interview_rows(
        session,
        org_id=org_id,
        interview_ids=[receipt.interview_id for receipt in receipts],
    )
    receipt_by_interview_id = {receipt.interview_id: receipt for receipt in receipts}
    for interview_id in sorted(receipt_by_interview_id):
        receipt = receipt_by_interview_id[interview_id]
        interview = interviews_by_id[interview_id]
        if interview.status != "ready" or not interview.analysis:
            _raise_writer_interview_context_changed()
        if int((interview.config or {}).get("revision", 1)) != receipt.transcript_revision:
            _raise_writer_interview_context_changed()
        reference = _writer_interview_voice_scope_reference(interview)
        current_study_public_id, current_study_scope_revision = reference or ("", "")
        if (
            current_study_public_id != receipt.study_public_id
            or current_study_scope_revision != receipt.study_scope_revision
            or bool(reference and _voice_model_requires_spoken_processing(interview.model))
            != receipt.requires_spoken_processing
        ):
            _raise_writer_interview_processing_scope_required()
        segments = (
            _writer_interview_segments(session, interview_id=interview.id)
            if receipt.mode == "transcript"
            else []
        )
        material = _writer_interview_material(
            interview,
            mode=receipt.mode,
            include_methodology=receipt.include_methodology,
            segments=segments,
        )
        if _writer_interview_material_fingerprint(material) != receipt.material_fingerprint:
            _raise_writer_interview_context_changed()
    _lock_and_validate_writer_voice_scopes(
        session, org_id=org_id, interviews=list(interviews_by_id.values())
    )
    fence_agent_turn(session)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the chat routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/writer/{doc_id}/chat")
    def writer_chat_history(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            _persist_specialist_terminal_receipts_for_history(
                session,
                kind="manuscript",
                resource_id=doc_id,
                org_id=ctx.org_id,
                user_id=ctx.user_id,
            )
            rows = session.scalars(
                select(WriterMessageRow)
                .where(WriterMessageRow.document_id == doc.id)
                .order_by(WriterMessageRow.created_at, WriterMessageRow.id)
            ).all()
            return [
                {
                    "id": row.id,
                    "role": row.role,
                    "content": row.content,
                    "payload": row.payload,
                    "created_at": row.created_at.isoformat(),
                }
                for row in rows
                if _specialist_history_message_visible(row, user_id=ctx.user_id)
            ]

    @router.delete("/writer/{doc_id}/chat")
    def clear_writer_chat(
        doc_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            return _reset_specialist_chat(
                session,
                kind="manuscript",
                resource_id=doc.public_id,
                resource=doc,
                org_id=ctx.org_id,
            )

    router.post("/writer/{doc_id}/chat")(writer_chat)

    @router.post("/writer/{doc_id}/chat/stream")
    def writer_chat_stream(
        doc_id: str,
        body: WriterChatRequest,
        request: Request,
        ctx: AuthContext = Depends(require_session),
    ) -> StreamingResponse:
        return _specialist_chat_sse(
            kind="manuscript",
            resource_id=doc_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            last_event_id=_last_sse_event_id(request),
            worker=lambda: writer_chat(doc_id, body, ctx),
            authorize=lambda session: _owned_writer_doc(session, doc_id, ctx, minimum="editor"),
        )

    return router

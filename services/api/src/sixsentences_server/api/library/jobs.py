"""Library service: jobs helpers."""

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from sixsentences_server.acquisition.pdf import extract_page_texts_preserving_paragraphs
from sixsentences_server.acquisition.service import acquire_for_run, default_acquisition_service
from sixsentences_server.acquisition.store import LocalDocumentStore
from sixsentences_server.api.library.helpers import (
    _paper_enrichment_identity,
    _paper_enrichment_library_snapshot,
    _paper_enrichment_protected_fields,
    _translate_document_page_text,
)
from sixsentences_server.api.shared.runs import _final_decisions
from sixsentences_server.config import get_settings
from sixsentences_server.connectors.openalex import OpenAlexClient
from sixsentences_server.core.db import (
    DocumentRow,
    Org,
    PaperEnrichmentRow,
    Run,
    RunEvent,
    WorkRow,
    db_session,
)
from sixsentences_server.core.models import StageName
from sixsentences_server.documents.enrichment import (
    CrossrefClient,
    PaperEnrichmentError,
    StrongPaperIdentity,
    discover_missing_metadata,
    strong_identity,
)
from sixsentences_server.documents.translation import (
    LANGUAGE_NAMES,
    MAX_TRANSLATION_PAGES,
    TRANSLATION_VERSION,
    pdf_page_count,
    read_manifest,
    render_translated_pdf,
    translation_paths,
    utc_now_iso,
    write_manifest,
)
from sixsentences_server.reporting.exports import works_for_run


def _acquire_documents(run_id: int) -> None:
    """Background task: fetch open-access PDFs for a completed run's included
    works (fallback: the top-ranked works when nothing was included)."""
    with db_session() as session:
        run = session.get(Run, run_id)
        if run is None:
            return
        works = works_for_run(session, run_id)
        final = _final_decisions(session, run_id, run.org_id)
        included_ids = {wid for wid, d in final.items() if d.verdict == "include"}
        targets = [w for w in works if w.id in included_ids] or works[:25]
        targets = targets[:40]
        try:
            summary = acquire_for_run(session, run, targets, service=default_acquisition_service())
        except Exception:
            logging.getLogger(__name__).exception("document acquisition for run %s failed", run_id)
            return
        session.add(
            RunEvent(
                org_id=run.org_id,
                run_id=run_id,
                stage=StageName.ACQUISITION.value,
                event="acquisition_done",
                payload={
                    "sought": summary.sought,
                    "retrieved": summary.retrieved,
                    "not_retrieved": summary.not_retrieved,
                    "parsed": summary.parsed,
                    "by_legal_basis": summary.by_legal_basis,
                    "on_demand": True,
                    "note": "open-access sources only; legal basis recorded per document",
                },
            )
        )


def _execute_document_translation(document_id: int, org_id: int, language: str) -> None:
    """Translate every source page and render a resumable reading-edition PDF."""
    settings = get_settings()
    paths = None
    manifest: dict[str, Any] | None = None
    try:
        with db_session() as session:
            doc = session.get(DocumentRow, document_id)
            if doc is None or doc.org_id != org_id or (not doc.checksum):
                return
            if language not in LANGUAGE_NAMES:
                return
            if session.get(Org, org_id) is None:
                return
            checksum = doc.checksum
            work = session.get(WorkRow, doc.work_id)
            title = work.title if work is not None else "Untitled paper"
        content = LocalDocumentStore(settings.documents_dir).get(checksum)
        if content is None:
            raise RuntimeError("stored source PDF is missing")
        page_count = pdf_page_count(content)
        if page_count < 1:
            raise RuntimeError("source PDF has no readable pages")
        if page_count > MAX_TRANSLATION_PAGES:
            raise RuntimeError("source PDF exceeds the translation page limit")
        pages = extract_page_texts_preserving_paragraphs(content, max_pages=page_count)
        if len(pages) != page_count:
            raise RuntimeError("source PDF text extraction ended before the final page")
        paths = translation_paths(
            settings.documents_dir,
            checksum=checksum,
            org_id=org_id,
            document_id=document_id,
            language=language,
        )
        manifest = read_manifest(paths.manifest) or {}
        manifest.update(
            {
                "version": TRANSLATION_VERSION,
                "status": "running",
                "document_id": document_id,
                "org_id": org_id,
                "checksum": checksum,
                "language": language,
                "page_count": page_count,
                "error": None,
                "updated_at": utc_now_iso(),
            }
        )
        manifest.setdefault("created_at", utc_now_iso())
        write_manifest(paths.manifest, manifest)
        translated_pages: list[str] = []
        pages_without_text: list[int] = []
        for page_number, source_text in enumerate(pages, start=1):
            page_file = paths.page(page_number, language)
            if page_file.is_file():
                translated = page_file.read_text(encoding="utf-8")
            elif not source_text.strip():
                translated = ""
                page_file.parent.mkdir(parents=True, exist_ok=True)
                page_file.write_text("", encoding="utf-8")
            else:
                manifest["current_page"] = page_number
                manifest["updated_at"] = utc_now_iso()
                write_manifest(paths.manifest, manifest)
                with db_session() as page_session:
                    org = page_session.get(Org, org_id)
                    if org is None:
                        raise RuntimeError("translation workspace no longer exists")
                    translated = _translate_document_page_text(
                        page_session,
                        org=org,
                        document_id=document_id,
                        page_number=page_number,
                        language=language,
                        source_text=source_text,
                    )
                page_file.parent.mkdir(parents=True, exist_ok=True)
                page_file.write_text(translated, encoding="utf-8")
            translated_pages.append(translated)
            if not source_text.strip():
                pages_without_text.append(page_number)
            manifest["completed_pages"] = page_number
            manifest["pages_without_text"] = pages_without_text
            manifest["updated_at"] = utc_now_iso()
            write_manifest(paths.manifest, manifest)
        manifest["status"] = "rendering"
        manifest["updated_at"] = utc_now_iso()
        write_manifest(paths.manifest, manifest)
        pdf = render_translated_pdf(
            title=title,
            language=language,
            language_name=LANGUAGE_NAMES[language],
            translated_pages=translated_pages,
            pages_without_text=pages_without_text,
            command=settings.tectonic_cmd,
        )
        paths.pdf.parent.mkdir(parents=True, exist_ok=True)
        paths.pdf.write_bytes(pdf)
        manifest.update(
            {
                "status": "completed",
                "completed_pages": len(pages),
                "current_page": None,
                "pages_without_text": pages_without_text,
                "error": None,
                "updated_at": utc_now_iso(),
            }
        )
        write_manifest(paths.manifest, manifest)
    except Exception:
        logging.getLogger(__name__).exception(
            "document translation failed for document %s", document_id
        )
        if paths is not None:
            current = read_manifest(paths.manifest) or manifest or {}
            current.update(
                {
                    "status": "failed",
                    "error": "The translation paused before it finished. Retry to continue from the last completed page.",
                    "updated_at": utc_now_iso(),
                }
            )
            write_manifest(paths.manifest, current)
        raise


def _execute_paper_enrichment(enrichment_id: int) -> None:
    """Resolve one frozen strong identity outside the receipt transaction."""
    identity: StrongPaperIdentity
    current_metadata: dict[str, Any]
    protected_fields: set[str]
    attempt_number: int
    with db_session() as session:
        row = session.scalar(
            select(PaperEnrichmentRow)
            .where(PaperEnrichmentRow.id == enrichment_id)
            .with_for_update()
        )
        if row is None or row.status in {"cancelled", "completed", "applied"}:
            return
        if row.status not in {"queued", "running"}:
            return
        try:
            _, members, metadata_rows, _, snapshot = _paper_enrichment_library_snapshot(
                session, org_id=row.org_id, document_id=row.document_id
            )
        except HTTPException:
            row.status = "failed"
            row.error_code = "paper_enrichment_paper_missing"
            row.error_message = "This Library paper is no longer available."
            row.finished_at = datetime.now(UTC)
            return
        if snapshot["revision"] != row.source_revision:
            row.status = "failed"
            row.error_code = "paper_enrichment_source_changed"
            row.error_message = "The paper metadata changed. Start a new check."
            row.finished_at = datetime.now(UTC)
            return
        frozen_identity = strong_identity(
            snapshot["metadata"],
            work_id=next(member.work_id for member in members if member.id == row.document_id),
        )
        identity = _paper_enrichment_identity(row)
        if (
            frozen_identity is None
            or frozen_identity.kind != identity.kind
            or frozen_identity.value != identity.value
        ):
            row.status = "failed"
            row.error_code = "paper_enrichment_identity_changed"
            row.error_message = "The paper identifier changed. Start a new check."
            row.finished_at = datetime.now(UTC)
            return
        row.status = "running"
        row.attempt_count += 1
        attempt_number = row.attempt_count
        row.started_at = datetime.now(UTC)
        row.error_code = ""
        row.error_message = ""
        current_metadata = dict(snapshot["metadata"])
        protected_fields = _paper_enrichment_protected_fields(members, metadata_rows)
    settings = get_settings()
    try:
        suggestions, sources = discover_missing_metadata(
            client=OpenAlexClient(
                mailto=settings.openalex_mailto, api_key=settings.openalex_api_key
            ),
            crossref_client=CrossrefClient(mailto=settings.openalex_mailto),
            identity=identity,
            current_metadata=current_metadata,
            protected_fields=protected_fields,
            max_suggestions=32,
        )
    except PaperEnrichmentError as exc:
        error_code = exc.code
        error_message = str(exc)
        suggestions = []
        sources = []
    except Exception:
        logging.getLogger(__name__).exception(
            "paper enrichment provider failed", extra={"enrichment_id": enrichment_id}
        )
        error_code = "paper_enrichment_provider_failed"
        error_message = "The public metadata provider is unavailable. Please retry."
        suggestions = []
        sources = []
    else:
        error_code = ""
        error_message = ""
    with db_session() as session:
        row = session.scalar(
            select(PaperEnrichmentRow)
            .where(PaperEnrichmentRow.id == enrichment_id)
            .with_for_update()
        )
        if row is None or row.status != "running" or row.attempt_count != attempt_number:
            return
        try:
            _, _, _, _, snapshot = _paper_enrichment_library_snapshot(
                session, org_id=row.org_id, document_id=row.document_id
            )
        except HTTPException:
            row.status = "failed"
            row.error_code = "paper_enrichment_paper_missing"
            row.error_message = "This Library paper is no longer available."
            row.finished_at = datetime.now(UTC)
            return
        if snapshot["revision"] != row.source_revision:
            row.status = "failed"
            row.error_code = "paper_enrichment_source_changed"
            row.error_message = "The paper metadata changed. Start a new check."
            row.finished_at = datetime.now(UTC)
            return
        row.finished_at = datetime.now(UTC)
        if error_code:
            row.status = "failed"
            row.error_code = error_code
            row.error_message = error_message
            return
        row.status = "completed"
        row.suggestions = suggestions
        row.provider_receipts = sources
        row.error_code = ""
        row.error_message = ""

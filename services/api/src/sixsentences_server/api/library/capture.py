"""Library service: capture routes (4 operations under /browser-capture)."""

import base64
import binascii
import hashlib
import json
import re
import secrets
import time
from collections.abc import Sized
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.upload import extract_pdf_capture_metadata, is_verified_work_id
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.library.helpers import (
    BrowserCaptureBibliographicMetadata,
    LibraryWebSourceCreate,
    _browser_capture_web_url,
    _capture_bibliographic_metadata,
    _capture_canonical_hash,
    _capture_metadata_identity_keys,
    _capture_paper_identity_url,
    _capture_text,
    _original_capture_url,
    _remove_document_blobs,
)
from sixsentences_server.api.library.web_sources import save_library_web_source
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.documents import (
    DocumentCreate,
    _capture_checksum_document,
    _capture_doi_identity,
    _capture_identity_document,
    _capture_merge_metadata,
    _capture_transaction_lock,
    _effective_document_doi,
    _ensure_capture_library_original,
    _fill_capture_metadata,
    _ingest_request,
    _merge_capture_authors,
    _merge_capture_library_documents,
)
from sixsentences_server.api.shared.projects import _owned_project
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    BrowserCapturedPaperMetadataRow,
    BrowserCaptureReceiptRow,
    DocumentRow,
    Project,
    WorkRow,
    db_session,
)
from sixsentences_server.core.limits import (
    MAX_BROWSER_CAPTURE_PDF_BASE64_CHARS,
    MAX_BROWSER_CAPTURE_PDF_BYTES,
)


class BrowserCaptureWebCreate(BaseModel):
    """Least-privilege payload for one explicit web-page capture."""

    model_config = ConfigDict(extra="forbid")
    capture_id: str = Field(min_length=16, max_length=100, pattern="^[A-Za-z0-9_.:-]+$")
    url: str = Field(min_length=8, max_length=4000)
    canonical_url: str | None = Field(default=None, max_length=4000)
    title: str = Field(min_length=1, max_length=500)
    site_name: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=2000)
    selected_excerpt: str = Field(default="", max_length=4000)
    source_kind: Literal["web"] = "web"
    captured_at: datetime
    extension_version: str = Field(min_length=1, max_length=32)

    @field_validator("title")
    @classmethod
    def validate_visible_title(cls, value: str) -> str:
        normalized = _capture_text(value, 500)
        if not normalized:
            raise ValueError("title must contain visible text")
        return normalized

    @field_validator("extension_version")
    @classmethod
    def validate_visible_extension_version(cls, value: str) -> str:
        normalized = _capture_text(value, 32)
        if not normalized:
            raise ValueError("extension_version must contain visible text")
        return normalized


class BrowserCapturePaperCreate(BaseModel):
    capture_id: str = Field(min_length=16, max_length=100, pattern="^[A-Za-z0-9_.:-]+$")
    filename: str = Field(min_length=1, max_length=300)
    content_base64: str = Field(max_length=MAX_BROWSER_CAPTURE_PDF_BASE64_CHARS)
    source_url: str = Field(min_length=8, max_length=4000)
    pdf_url: str | None = Field(default=None, max_length=4000)
    canonical_url: str | None = Field(default=None, max_length=4000)
    sha256: str = Field(min_length=64, max_length=64, pattern="^[a-f0-9]{64}$")
    project_id: int | None = None
    title: str = Field(default="", max_length=500)
    authors: list[str] = Field(default_factory=list, max_length=50)
    published_at: str | None = Field(default=None, max_length=40)
    description: str = Field(default="", max_length=2000)
    selected_excerpt: str = Field(default="", max_length=4000)
    doi: str = Field(default="", max_length=300)
    captured_at: datetime | None = None
    extension_version: str = Field(default="", max_length=32)
    metadata_fields: list[str] = Field(default_factory=list, max_length=50)
    metadata: BrowserCaptureBibliographicMetadata | None = None

    @field_validator("authors")
    @classmethod
    def validate_paper_authors(cls, values: list[str]) -> list[str]:
        if any(len(value) > 200 for value in values):
            raise ValueError("author entries are limited to 200 characters")
        return values

    @field_validator("metadata_fields")
    @classmethod
    def validate_paper_fields(cls, values: list[str]) -> list[str]:
        if any(len(value) > 80 for value in values):
            raise ValueError("metadata field entries are limited to 80 characters")
        return values


def _enforce_browser_capture_pdf_size(content: Sized) -> None:
    """Reject decoded Browser Capture bytes above the in-browser hard limit."""
    if len(content) > MAX_BROWSER_CAPTURE_PDF_BYTES:
        raise HTTPException(413, "Browser Capture PDFs are limited to 50 MiB")


class BrowserCaptureCitationCreate(BaseModel):
    capture_id: str = Field(min_length=16, max_length=100, pattern="^[A-Za-z0-9_.:-]+$")
    source_url: str = Field(min_length=8, max_length=4000)
    canonical_url: str | None = Field(default=None, max_length=4000)
    title: str = Field(min_length=1, max_length=500)
    authors: list[str] = Field(default_factory=list, max_length=50)
    published_at: str | None = Field(default=None, max_length=40)
    description: str = Field(default="", max_length=2000)
    selected_excerpt: str = Field(default="", max_length=4000)
    doi: str = Field(default="", max_length=300)
    project_id: int | None = None
    captured_at: datetime
    extension_version: str = Field(min_length=1, max_length=32)
    metadata_fields: list[str] = Field(default_factory=list, max_length=50)
    metadata: BrowserCaptureBibliographicMetadata | None = None

    @field_validator("authors")
    @classmethod
    def validate_citation_authors(cls, values: list[str]) -> list[str]:
        if any(len(value) > 200 for value in values):
            raise ValueError("author entries are limited to 200 characters")
        return values

    @field_validator("metadata_fields")
    @classmethod
    def validate_citation_fields(cls, values: list[str]) -> list[str]:
        if any(len(value) > 80 for value in values):
            raise ValueError("metadata field entries are limited to 80 characters")
        return values


def _capture_filename_identity(value: str) -> str:
    """Normalize a filename or URL path for conservative title comparison."""
    decoded = unquote(value).rsplit("/", 1)[-1]
    without_suffix = re.sub("\\.pdf[.]*$", "", decoded, flags=re.IGNORECASE)
    return "".join(character for character in without_suffix.casefold() if character.isalnum())


def _capture_title_is_filename(title: str | None, *, filename: str, source_url: str) -> bool:
    """Identify only obvious generic or filename-derived fallback titles."""
    identity = _capture_filename_identity(title or "")
    if not identity:
        return True
    if identity in {
        "paper",
        "document",
        "content",
        "capturedpaper",
        "uploadeddocument",
    }:
        return True
    candidates = {
        _capture_filename_identity(filename),
        _capture_filename_identity(urlsplit(source_url).path),
    }
    return identity in candidates - {""}


_MAX_CAPTURE_AUTHORS = 100


def _capture_effective_document_title(
    session: Session, document: DocumentRow, *, fallback: str
) -> str:
    """Return the org-private reviewed title used by the Library."""
    private_metadata = session.scalar(
        select(BrowserCapturedPaperMetadataRow).where(
            BrowserCapturedPaperMetadataRow.org_id == document.org_id,
            BrowserCapturedPaperMetadataRow.document_id == document.id,
        )
    )
    if private_metadata is not None:
        manual_fields = set((private_metadata.provenance or {}).get("manual_fields") or [])
        if private_metadata.title or "title" in manual_fields:
            return private_metadata.title
    work = session.get(WorkRow, document.work_id)
    return work.title if work is not None and work.title else fallback


def _copy_document_attachment(
    target: DocumentRow, source: DocumentRow, *, source_url: str | None = None
) -> None:
    """Upgrade a metadata-only row with one already-persisted attachment."""
    target.status = source.status
    target.source = source.source
    target.legal_basis = source.legal_basis
    target.license = source.license
    target.version = source.version
    target.url = source_url or target.url or source.url
    target.content_type = source.content_type
    target.checksum = source.checksum
    target.byte_size = source.byte_size
    target.storage_path = source.storage_path
    target.text_status = source.text_status
    target.reason = source.reason
    target.retrieved_at = source.retrieved_at
    if is_verified_work_id(source.work_id):
        target.work_id = source.work_id
    if target.project_id is None:
        target.project_id = source.project_id
    if not target.folder:
        target.folder = source.folder


def _canonical_capture_receipt_document(
    session: Session,
    *,
    receipt: BrowserCaptureReceiptRow,
    org_id: int,
    doi_identity: str,
    canonical_url_hash: str,
    checksum: str,
) -> tuple[DocumentRow, list[str]]:
    """Retarget a legacy receipt to its durable, strong-identity winner."""
    receipt_document = (
        session.get(DocumentRow, receipt.document_id) if receipt.document_id is not None else None
    )
    if receipt_document is None or receipt_document.org_id != org_id:
        raise HTTPException(409, "the original captured paper no longer exists")
    warning_codes: list[str] = []
    checksum_document = _capture_checksum_document(session, org_id=org_id, checksum=checksum)
    if checksum_document is not None and checksum_document.run_id is not None:
        checksum_document = _ensure_capture_library_original(session, checksum_document)
    identity_document = _capture_identity_document(
        session,
        org_id=org_id,
        doi_identity=doi_identity,
        canonical_url_hash=canonical_url_hash,
    )
    if checksum_document is not None:
        winner = checksum_document
        winner_doi = _effective_document_doi(session, winner)
        if winner_doi and doi_identity and (winner_doi != doi_identity):
            warning_codes.append("conflicting_doi_for_identical_pdf")
        elif identity_document is not None and identity_document.id != winner.id:
            if (
                identity_document.storage_path is None
                or identity_document.checksum == winner.checksum
            ):
                _merge_capture_library_documents(
                    session, winner=winner, loser=identity_document, org_id=org_id
                )
            else:
                warning_codes.append("conflicting_doi_for_identical_pdf")
    elif identity_document is not None:
        winner = identity_document
    else:
        winner = _ensure_capture_library_original(session, receipt_document)
    if (
        receipt_document.id != winner.id
        and receipt_document.run_id is None
        and (receipt_document.storage_path is None or receipt_document.checksum == winner.checksum)
    ):
        _merge_capture_library_documents(
            session, winner=winner, loser=receipt_document, org_id=org_id
        )
    receipt.document_id = winner.id
    return (winner, warning_codes)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the capture routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/browser-capture/revision")
    def browser_capture_revision(
        response: Response, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, int]:
        """Cheap org-local invalidation cursor for an open web Library."""
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            revision = session.scalar(
                select(func.max(BrowserCaptureReceiptRow.id)).where(
                    BrowserCaptureReceiptRow.org_id == ctx.org_id
                )
            )
        return {"revision": int(revision or 0)}

    @router.post("/browser-capture/papers", status_code=201)
    def save_browser_capture_paper(
        body: BrowserCapturePaperCreate,
        response: Response,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Ingest only explicitly confirmed bytes from the reviewed PDF source."""
        source_url = _original_capture_url(body.source_url)
        pdf_url = _original_capture_url(body.pdf_url or body.source_url)
        canonical_source_url = _capture_paper_identity_url(body.canonical_url or body.source_url)
        if urlsplit(canonical_source_url).hostname != urlsplit(source_url).hostname:
            canonical_source_url = _capture_paper_identity_url(body.source_url)
        if body.project_id is not None:
            with db_session() as session:
                _owned_project(session, body.project_id, ctx)
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "content_base64 is not valid base64") from exc
        _enforce_browser_capture_pdf_size(content)
        if content[:5] != b"%PDF-":
            raise HTTPException(422, "Browser Capture accepts PDF bytes only")
        checksum = hashlib.sha256(content).hexdigest()
        if not secrets.compare_digest(checksum, body.sha256):
            raise HTTPException(422, "PDF checksum does not match the confirmed bytes")
        clean_doi = _capture_doi_identity(_capture_text(body.doi, 300))
        canonical_source_hash = _capture_canonical_hash(canonical_source_url)
        submitted_title = _capture_text(body.title, 500)
        submitted_authors = [
            clean for author in body.authors if (clean := _capture_text(author, 200))
        ]
        clean_published_at = _capture_text(body.published_at or "", 40) or None
        submitted_description = _capture_text(body.description, 2000)
        selected_excerpt = _capture_text(body.selected_excerpt, 4000)
        submitted_bibliographic_metadata = _capture_bibliographic_metadata(body.metadata)
        receipt_payload = hashlib.sha256(
            json.dumps(
                {
                    "checksum": checksum,
                    "filename": body.filename,
                    "project_id": body.project_id,
                    "source_url": source_url,
                    "pdf_url": pdf_url,
                    "canonical_url": canonical_source_url,
                    "title": _capture_text(body.title, 500),
                    "authors": [_capture_text(author, 200) for author in body.authors],
                    "published_at": body.published_at,
                    "description": _capture_text(body.description, 2000),
                    "doi": _capture_text(body.doi, 300),
                    **({"selected_excerpt": selected_excerpt} if selected_excerpt else {}),
                    **(
                        {"metadata": submitted_bibliographic_metadata}
                        if submitted_bibliographic_metadata
                        else {}
                    ),
                    "captured_at": body.captured_at.isoformat()
                    if body.captured_at is not None
                    else None,
                    "extension_version": _capture_text(body.extension_version, 32),
                    "metadata_fields": [_capture_text(field, 80) for field in body.metadata_fields],
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            elif session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(
                    session,
                    ctx.org_id,
                    f"capture:{body.capture_id}",
                    *_capture_metadata_identity_keys(
                        doi_identity=clean_doi,
                        canonical_url=canonical_source_url,
                        checksum=checksum,
                    ),
                )
            receipt_statement = select(BrowserCaptureReceiptRow).where(
                BrowserCaptureReceiptRow.org_id == ctx.org_id,
                BrowserCaptureReceiptRow.capture_id == body.capture_id,
            )
            if session.get_bind().dialect.name != "sqlite":
                receipt_statement = receipt_statement.with_for_update()
            finalized_receipt = session.scalar(receipt_statement)
            if finalized_receipt is not None:
                if finalized_receipt.payload_sha256 != receipt_payload:
                    raise HTTPException(409, "capture_id was already used for different content")
                if finalized_receipt.document_id is not None:
                    existing, warning_codes = _canonical_capture_receipt_document(
                        session,
                        receipt=finalized_receipt,
                        org_id=ctx.org_id,
                        doi_identity=clean_doi,
                        canonical_url_hash=canonical_source_hash,
                        checksum=checksum,
                    )
                    effective_title = _capture_effective_document_title(
                        session, existing, fallback=submitted_title or body.filename
                    )
                    response.status_code = 200
                    return {
                        "capture_id": body.capture_id,
                        "status": "already_saved",
                        "metadata_fields_added": [],
                        "item": {
                            "id": existing.id,
                            "kind": "paper",
                            "title": effective_title,
                        },
                        "has_file": bool(existing.storage_path),
                        "warnings": sorted(set(warning_codes)),
                    }
        pdf_metadata = extract_pdf_capture_metadata(content)
        clean_title = submitted_title
        document_fields: set[str] = set()
        if pdf_metadata.title and _capture_title_is_filename(
            clean_title, filename=body.filename, source_url=source_url
        ):
            clean_title = pdf_metadata.title
            document_fields.add("title")
        clean_authors = list(submitted_authors)
        if not clean_authors and pdf_metadata.authors:
            clean_authors = list(pdf_metadata.authors)
            document_fields.add("authors")
        clean_description = submitted_description
        if not clean_description and pdf_metadata.abstract:
            clean_description = pdf_metadata.abstract
            document_fields.add("abstract")
        bibliographic_metadata = dict(submitted_bibliographic_metadata)
        if pdf_metadata.item_type and bibliographic_metadata.get("item_type") in {
            None,
            "document",
            "pdf",
        }:
            bibliographic_metadata["item_type"] = pdf_metadata.item_type
            document_fields.add("item_type")
        if pdf_metadata.publisher and "publisher" not in bibliographic_metadata:
            bibliographic_metadata["publisher"] = pdf_metadata.publisher
            document_fields.add("publisher")
        if "format" not in bibliographic_metadata:
            bibliographic_metadata["format"] = "PDF"
            document_fields.add("format")
        capture_metadata_fields = list(
            dict.fromkeys(
                cleaned
                for field in [*body.metadata_fields, *pdf_metadata.fields]
                if (cleaned := _capture_text(field, 80))
            )
        )[:50]
        provenance_timestamp = (
            body.captured_at.isoformat()
            if body.captured_at is not None
            else datetime.now(UTC).isoformat()
        )
        document_provenance = {"source": "document", "updated_at": provenance_timestamp}
        pdf_document_provenance: dict[str, Any] = {}
        if pdf_metadata.fields:
            pdf_document_provenance["metadata_fields"] = list(pdf_metadata.fields)
        if pdf_metadata.document_date:
            pdf_document_provenance["creation_date"] = pdf_metadata.document_date

        def apply_capture_metadata(
            session: Session,
            document: DocumentRow,
            *,
            warning_codes: list[str] | None = None,
        ) -> tuple[list[str], str]:
            if session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(
                    session,
                    ctx.org_id,
                    *_capture_metadata_identity_keys(
                        doi_identity=clean_doi,
                        canonical_url=canonical_source_url,
                        checksum=checksum,
                    ),
                )
            if not document.url:
                document.url = pdf_url
            if body.project_id is not None and document.project_id is None:
                document.project_id = body.project_id
            work = session.get(WorkRow, document.work_id)
            if work is None:
                return ([], clean_title or body.filename)
            work_doi = _capture_doi_identity(work.doi)
            private_metadata = session.scalar(
                select(BrowserCapturedPaperMetadataRow).where(
                    BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                    BrowserCapturedPaperMetadataRow.document_id == document.id,
                )
            )
            if private_metadata is None:
                work_payload = dict(work.payload or {})
                conflict = bool(clean_doi and work_doi and (clean_doi != work_doi))
                if conflict and warning_codes is not None:
                    warning_codes.append("conflicting_doi_for_identical_pdf")
                if conflict:
                    private_metadata = _capture_merge_metadata(session, document)
                else:
                    effective_title = work.title or ""
                    if effective_title in {"Captured paper", "Captured paper citation"}:
                        effective_title = ""
                    private_metadata = BrowserCapturedPaperMetadataRow(
                        org_id=ctx.org_id,
                        user_id=ctx.user_id,
                        document_id=document.id,
                        title=effective_title,
                        authors=list(work_payload.get("authors") or []),
                        doi=work_doi,
                        doi_identity=work_doi or None,
                        published_at=str(work.year) if work.year else None,
                        description=str(work_payload.get("abstract") or ""),
                        source_url=document.url or source_url,
                        canonical_url=canonical_source_url,
                        canonical_url_hash=canonical_source_hash,
                        pdf_checksum=checksum,
                    )
                    session.add(private_metadata)
            document_metadata_fields_added: list[str] = []
            applied_document_fields: set[str] = set()
            stored_provenance = dict(private_metadata.provenance or {})
            manual_fields = set(stored_provenance.get("manual_fields") or [])
            stored_field_provenance = dict(stored_provenance.get("field_provenance") or {})
            if (
                "title" in document_fields
                and "title" not in manual_fields
                and _capture_title_is_filename(
                    private_metadata.title,
                    filename=body.filename,
                    source_url=source_url,
                )
            ):
                private_metadata.title = clean_title
                stored_field_provenance["title"] = document_provenance
                applied_document_fields.add("title")
                document_metadata_fields_added.append("title")
            stored_bibliographic = dict(stored_provenance.get("bibliographic") or {})
            if (
                "item_type" in document_fields
                and "item_type" not in manual_fields
                and (stored_bibliographic.get("item_type") in {None, "document", "pdf"})
            ):
                stored_bibliographic["item_type"] = bibliographic_metadata["item_type"]
                stored_field_provenance["item_type"] = document_provenance
                applied_document_fields.add("item_type")
                document_metadata_fields_added.append("bibliographic.item_type")
            if document_metadata_fields_added:
                if stored_bibliographic:
                    stored_provenance["bibliographic"] = stored_bibliographic
                stored_provenance["field_provenance"] = stored_field_provenance
                private_metadata.provenance = stored_provenance
            existing_doi = _capture_doi_identity(private_metadata.doi)
            work_payload = dict(work.payload or {})
            if "authors" not in set((private_metadata.provenance or {}).get("manual_fields") or []):
                private_metadata.authors, _ = _merge_capture_authors(
                    list(private_metadata.authors or []),
                    list(work_payload.get("authors") or []),
                )
            capture_authors = clean_authors
            if "authors" in document_fields and private_metadata.authors:
                capture_authors = []
            incoming_doi = clean_doi
            if existing_doi and incoming_doi and (existing_doi != incoming_doi):
                incoming_doi = ""
                if warning_codes is not None:
                    warning_codes.append("conflicting_doi_for_identical_pdf")
            identity_conflict = bool(
                warning_codes and "conflicting_doi_for_identical_pdf" in warning_codes
            )
            added = _fill_capture_metadata(
                private_metadata,
                title=clean_title,
                authors=capture_authors,
                doi=incoming_doi,
                published_at=clean_published_at,
                description=clean_description,
                source_url=private_metadata.source_url if identity_conflict else source_url,
                canonical_url=private_metadata.canonical_url
                if identity_conflict
                else canonical_source_url,
                provenance={
                    "capture_id": body.capture_id,
                    "attachment": "pdf",
                    "captured_at": body.captured_at.isoformat()
                    if body.captured_at is not None
                    else None,
                    "extension_version": _capture_text(body.extension_version, 32),
                    "metadata_fields": capture_metadata_fields,
                    "selected_excerpt": selected_excerpt,
                    "bibliographic": bibliographic_metadata,
                    **(
                        {"pdf_document": pdf_document_provenance} if pdf_document_provenance else {}
                    ),
                },
                pdf_checksum=checksum,
                author_limit=_MAX_CAPTURE_AUTHORS,
            )
            added.extend(document_metadata_fields_added)
            provenance = dict(private_metadata.provenance or {})
            document_added_fields = {
                "title": "title",
                "authors": "authors",
                "abstract": "description",
                "item_type": "bibliographic.item_type",
                "publisher": "bibliographic.publisher",
                "format": "bibliographic.format",
            }
            applied_document_fields.update(
                (
                    field
                    for field, added_field in document_added_fields.items()
                    if field in document_fields and added_field in added
                )
            )
            if applied_document_fields:
                field_provenance = dict(provenance.get("field_provenance") or {})
                for field in sorted(applied_document_fields):
                    if field_provenance.get(field) != document_provenance:
                        field_provenance[field] = document_provenance
                        added.append(f"provenance.field_provenance.{field}")
                provenance["field_provenance"] = field_provenance
                private_metadata.provenance = provenance
            if provenance.get("attachment") != "pdf":
                provenance["attachment"] = "pdf"
                private_metadata.provenance = provenance
                added.append("provenance.attachment")
            if warning_codes and "different_pdf_same_identity" in warning_codes:
                alternatives = list(provenance.get("alternative_attachments_observed") or [])
                alternative = {
                    "checksum": checksum,
                    "source_url": source_url,
                    "pdf_url": pdf_url,
                    "captured_at": body.captured_at.isoformat()
                    if body.captured_at is not None
                    else None,
                    "stored": False,
                }
                if not any(item.get("checksum") == checksum for item in alternatives):
                    alternatives.append(alternative)
                    provenance["alternative_attachments_observed"] = alternatives[-20:]
                    private_metadata.provenance = provenance
                    added.append("provenance.alternative_attachments_observed")
            if private_metadata.title or "title" in manual_fields:
                effective_title = private_metadata.title
            else:
                effective_title = work.title or clean_title or body.filename
            return (added, effective_title)

        claimed = False
        wait_for_receipt = False
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            elif session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(
                    session,
                    ctx.org_id,
                    f"capture:{body.capture_id}",
                    *_capture_metadata_identity_keys(
                        doi_identity=clean_doi,
                        canonical_url=canonical_source_url,
                        checksum=checksum,
                    ),
                )
            receipt_statement = select(BrowserCaptureReceiptRow).where(
                BrowserCaptureReceiptRow.org_id == ctx.org_id,
                BrowserCaptureReceiptRow.capture_id == body.capture_id,
            )
            if session.get_bind().dialect.name != "sqlite":
                receipt_statement = receipt_statement.with_for_update()
            receipt = session.scalar(receipt_statement)
            if receipt is not None:
                if receipt.payload_sha256 != receipt_payload:
                    raise HTTPException(409, "capture_id was already used for different content")
                if receipt.document_id is not None:
                    existing, warning_codes = _canonical_capture_receipt_document(
                        session,
                        receipt=receipt,
                        org_id=ctx.org_id,
                        doi_identity=clean_doi,
                        canonical_url_hash=canonical_source_hash,
                        checksum=checksum,
                    )
                    metadata_fields_added, effective_title = apply_capture_metadata(
                        session, existing, warning_codes=warning_codes
                    )
                    response.status_code = 200
                    return {
                        "capture_id": body.capture_id,
                        "status": "metadata_enriched" if metadata_fields_added else "already_saved",
                        "metadata_fields_added": metadata_fields_added,
                        "item": {
                            "id": existing.id,
                            "kind": "paper",
                            "title": effective_title,
                        },
                        "has_file": bool(existing.storage_path),
                        "warnings": sorted(set(warning_codes)),
                    }
                age = datetime.now(UTC) - receipt.created_at.replace(
                    tzinfo=receipt.created_at.tzinfo or UTC
                )
                if age < timedelta(minutes=5):
                    wait_for_receipt = True
                else:
                    receipt.created_at = datetime.now(UTC)
                    claimed = True
            else:
                session.add(
                    BrowserCaptureReceiptRow(
                        org_id=ctx.org_id,
                        user_id=ctx.user_id,
                        capture_id=body.capture_id,
                        payload_sha256=receipt_payload,
                        document_id=None,
                    )
                )
                try:
                    session.flush()
                except IntegrityError as exc:
                    session.rollback()
                    receipt = session.scalar(
                        select(BrowserCaptureReceiptRow).where(
                            BrowserCaptureReceiptRow.org_id == ctx.org_id,
                            BrowserCaptureReceiptRow.capture_id == body.capture_id,
                        )
                    )
                    if receipt is None:
                        raise HTTPException(409, "paper capture reservation raced; retry") from exc
                    if receipt.payload_sha256 != receipt_payload:
                        raise HTTPException(
                            409, "capture_id was already used for different content"
                        ) from exc
                    wait_for_receipt = True
                else:
                    claimed = True
            if session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(
                    session,
                    ctx.org_id,
                    *_capture_metadata_identity_keys(
                        doi_identity=clean_doi,
                        canonical_url=canonical_source_url,
                        checksum=checksum,
                    ),
                )
            warning_codes = []
            candidate = _capture_checksum_document(session, org_id=ctx.org_id, checksum=checksum)
            if candidate is not None:
                candidate = _ensure_capture_library_original(session, candidate)
            identity_existing = _capture_identity_document(
                session,
                org_id=ctx.org_id,
                doi_identity=clean_doi,
                canonical_url_hash=canonical_source_hash,
            )
            if (
                candidate is not None
                and identity_existing is not None
                and (candidate.id != identity_existing.id)
            ):
                existing_doi = _effective_document_doi(session, candidate)
                if existing_doi and clean_doi and (existing_doi != clean_doi):
                    warning_codes.append("conflicting_doi_for_identical_pdf")
                elif (
                    identity_existing.storage_path is None
                    or identity_existing.checksum == candidate.checksum
                ):
                    _merge_capture_library_documents(
                        session,
                        winner=candidate,
                        loser=identity_existing,
                        org_id=ctx.org_id,
                    )
                else:
                    warning_codes.append("conflicting_doi_for_identical_pdf")
            if candidate is None:
                candidate = identity_existing
                if candidate is not None and candidate.storage_path:
                    warning_codes.append("different_pdf_same_identity")
            if candidate is not None:
                if candidate.storage_path is None:
                    pass
                else:
                    metadata_fields_added, effective_title = apply_capture_metadata(
                        session, candidate, warning_codes=warning_codes
                    )
                    assert receipt is not None or claimed
                    reserved = receipt or session.scalar(
                        select(BrowserCaptureReceiptRow).where(
                            BrowserCaptureReceiptRow.org_id == ctx.org_id,
                            BrowserCaptureReceiptRow.capture_id == body.capture_id,
                        )
                    )
                    assert reserved is not None
                    reserved.document_id = candidate.id
                    response.status_code = 200
                    return {
                        "capture_id": body.capture_id,
                        "status": "metadata_enriched" if metadata_fields_added else "already_saved",
                        "metadata_fields_added": metadata_fields_added,
                        "item": {
                            "id": candidate.id,
                            "kind": "paper",
                            "title": effective_title,
                        },
                        "has_file": True,
                        "warnings": sorted(set(warning_codes)),
                    }
            placeholder_id = candidate.id if candidate is not None else None
        if wait_for_receipt:
            for _attempt in range(60):
                time.sleep(0.05)
                with db_session() as session:
                    receipt = session.scalar(
                        select(BrowserCaptureReceiptRow).where(
                            BrowserCaptureReceiptRow.org_id == ctx.org_id,
                            BrowserCaptureReceiptRow.capture_id == body.capture_id,
                        )
                    )
                    if receipt is None:
                        raise HTTPException(409, "paper capture failed; retry")
                    if not secrets.compare_digest(receipt.payload_sha256, receipt_payload):
                        raise HTTPException(409, "paper capture reservation was replaced; retry")
                    if receipt.document_id is None:
                        continue
                    replay_document = session.get(DocumentRow, receipt.document_id)
                    if replay_document is None or replay_document.org_id != ctx.org_id:
                        raise HTTPException(409, "the captured paper no longer exists")
                    warning_codes = []
                    metadata_fields_added, effective_title = apply_capture_metadata(
                        session, replay_document, warning_codes=warning_codes
                    )
                    response.status_code = 200
                    return {
                        "capture_id": body.capture_id,
                        "status": "metadata_enriched" if metadata_fields_added else "already_saved",
                        "metadata_fields_added": metadata_fields_added,
                        "item": {
                            "id": replay_document.id,
                            "kind": "paper",
                            "title": effective_title,
                        },
                        "has_file": bool(replay_document.storage_path),
                        "warnings": sorted(set(warning_codes)),
                    }
            raise HTTPException(409, "paper capture is still being processed; retry")
        try:
            result = _ingest_request(
                DocumentCreate(
                    filename=body.filename,
                    content_base64=None,
                    project_id=body.project_id,
                    url=None,
                ),
                ctx,
                None,
                private_metadata=True,
                predecoded_content=content,
            )
        except IntegrityError as exc:
            for _attempt in range(60):
                time.sleep(0.05)
                with db_session() as session:
                    raced_document = _capture_checksum_document(
                        session, org_id=ctx.org_id, checksum=checksum
                    )
                    if raced_document is None:
                        continue
                    receipt = session.scalar(
                        select(BrowserCaptureReceiptRow).where(
                            BrowserCaptureReceiptRow.org_id == ctx.org_id,
                            BrowserCaptureReceiptRow.capture_id == body.capture_id,
                        )
                    )
                    if receipt is None or receipt.payload_sha256 != receipt_payload:
                        raise HTTPException(409, "paper capture reservation was lost") from exc
                    warning_codes = []
                    metadata_fields_added, effective_title = apply_capture_metadata(
                        session, raced_document, warning_codes=warning_codes
                    )
                    receipt.document_id = raced_document.id
                    response.status_code = 200
                    return {
                        "capture_id": body.capture_id,
                        "status": "metadata_enriched" if metadata_fields_added else "already_saved",
                        "metadata_fields_added": metadata_fields_added,
                        "item": {
                            "id": raced_document.id,
                            "kind": "paper",
                            "title": effective_title,
                        },
                        "has_file": True,
                        "warnings": sorted(set(warning_codes)),
                    }
            with db_session() as session:
                session.execute(
                    delete(BrowserCaptureReceiptRow).where(
                        BrowserCaptureReceiptRow.org_id == ctx.org_id,
                        BrowserCaptureReceiptRow.capture_id == body.capture_id,
                        BrowserCaptureReceiptRow.document_id.is_(None),
                    )
                )
            raise HTTPException(409, "paper capture raced; retry") from exc
        except Exception:
            with db_session() as session:
                session.execute(
                    delete(BrowserCaptureReceiptRow).where(
                        BrowserCaptureReceiptRow.org_id == ctx.org_id,
                        BrowserCaptureReceiptRow.capture_id == body.capture_id,
                        BrowserCaptureReceiptRow.document_id.is_(None),
                    )
                )
            raise
        discarded_checksums: set[str] = set()
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            else:
                _capture_transaction_lock(
                    session,
                    ctx.org_id,
                    *_capture_metadata_identity_keys(
                        doi_identity=clean_doi,
                        canonical_url=canonical_source_url,
                        checksum=checksum,
                    ),
                )
            document_statement = select(DocumentRow).where(
                DocumentRow.id == int(result["id"]), DocumentRow.org_id == ctx.org_id
            )
            receipt_statement = select(BrowserCaptureReceiptRow).where(
                BrowserCaptureReceiptRow.org_id == ctx.org_id,
                BrowserCaptureReceiptRow.capture_id == body.capture_id,
            )
            if session.get_bind().dialect.name == "postgresql":
                document_statement = document_statement.with_for_update()
                receipt_statement = receipt_statement.with_for_update()
            staged_document = session.scalar(document_statement)
            receipt = session.scalar(receipt_statement)
            if staged_document is None:
                raise HTTPException(500, "captured paper was not persisted")
            if receipt is None or receipt.payload_sha256 != receipt_payload:
                raise HTTPException(409, "paper capture reservation was lost")
            final_warning_codes = list(result.get("warnings") or [])
            metadata_fields_added = list(result.get("metadata_fields_added") or [])
            status = "already_saved" if result.get("deduplicated") else "created"
            checksum_document = _capture_checksum_document(
                session, org_id=ctx.org_id, checksum=checksum
            )
            if checksum_document is not None and checksum_document.run_id is not None:
                checksum_document = _ensure_capture_library_original(session, checksum_document)
            identity_document = _capture_identity_document(
                session,
                org_id=ctx.org_id,
                doi_identity=clean_doi,
                canonical_url_hash=canonical_source_hash,
            )
            winner = checksum_document or staged_document
            winner_doi = _effective_document_doi(session, winner)
            if (
                identity_document is not None
                and identity_document.id != winner.id
                and (
                    winner_doi
                    and clean_doi
                    and (winner_doi != clean_doi)
                    or (
                        bool(result.get("deduplicated"))
                        and bool(winner.storage_path)
                        and bool(identity_document.storage_path)
                        and (winner.checksum != identity_document.checksum)
                    )
                )
            ):
                final_warning_codes.append("conflicting_doi_for_identical_pdf")
            elif identity_document is not None and identity_document.id != winner.id:
                if identity_document.storage_path is None:
                    _copy_document_attachment(identity_document, winner, source_url=pdf_url)
                    if winner.run_id is None:
                        _merge_capture_library_documents(
                            session,
                            winner=identity_document,
                            loser=winner,
                            org_id=ctx.org_id,
                        )
                    winner = identity_document
                    status = "pdf_attached"
                elif identity_document.checksum == winner.checksum:
                    if winner.id != identity_document.id and winner.run_id is None:
                        _merge_capture_library_documents(
                            session,
                            winner=identity_document,
                            loser=winner,
                            org_id=ctx.org_id,
                        )
                    winner = identity_document
                    status = "already_saved"
                else:
                    if staged_document.id != identity_document.id:
                        discarded_checksums.add(staged_document.checksum or "")
                        if session.get(DocumentRow, staged_document.id) is not None:
                            session.delete(staged_document)
                            session.flush()
                    winner = identity_document
                    status = "already_saved"
                    final_warning_codes.append("different_pdf_same_identity")
            elif winner.id != staged_document.id:
                if staged_document.run_id is None:
                    _merge_capture_library_documents(
                        session, winner=winner, loser=staged_document, org_id=ctx.org_id
                    )
                status = "already_saved"
            if placeholder_id is not None and winner.id == placeholder_id:
                status = "pdf_attached" if winner.storage_path else status
            newly_added, effective_title = apply_capture_metadata(
                session, winner, warning_codes=final_warning_codes
            )
            metadata_fields_added.extend(newly_added)
            metadata_fields_added = sorted(set(metadata_fields_added))
            receipt.document_id = winner.id
            result["id"] = winner.id
            if status != "created":
                response.status_code = 200
        for discarded_checksum in discarded_checksums - {""}:
            with db_session() as session:
                still_referenced = session.scalar(
                    select(func.count())
                    .select_from(DocumentRow)
                    .where(DocumentRow.checksum == discarded_checksum)
                )
            if not still_referenced:
                _remove_document_blobs([discarded_checksum])
        return {
            "capture_id": body.capture_id,
            "status": status,
            "metadata_fields_added": metadata_fields_added,
            "item": {"id": result["id"], "kind": "paper", "title": effective_title},
            "has_file": True,
            "source_url": source_url,
            "pdf_url": pdf_url,
            "warnings": sorted(set(final_warning_codes)),
        }

    @router.post("/browser-capture/citations", status_code=201)
    def save_browser_capture_citation(
        body: BrowserCaptureCitationCreate,
        response: Response,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Save scholarly landing-page metadata honestly without inventing a PDF."""
        source_url = _original_capture_url(body.source_url)
        canonical_url = _capture_paper_identity_url(body.canonical_url or body.source_url)
        if urlsplit(canonical_url).hostname != urlsplit(source_url).hostname:
            canonical_url = _capture_paper_identity_url(body.source_url)
        clean_title = _capture_text(body.title, 500)
        clean_authors = [clean for author in body.authors if (clean := _capture_text(author, 200))][
            :50
        ]
        clean_doi = _capture_doi_identity(_capture_text(body.doi, 300))
        selected_excerpt = _capture_text(body.selected_excerpt, 4000)
        bibliographic_metadata = _capture_bibliographic_metadata(body.metadata)
        canonical_url_hash = _capture_canonical_hash(canonical_url)
        payload = {
            "source_url": source_url,
            "canonical_url": canonical_url,
            "title": clean_title,
            "authors": clean_authors,
            "published_at": body.published_at,
            "description": _capture_text(body.description, 2000),
            "doi": clean_doi,
            "project_id": body.project_id,
            **({"selected_excerpt": selected_excerpt} if selected_excerpt else {}),
            **({"metadata": bibliographic_metadata} if bibliographic_metadata else {}),
        }
        payload_sha256 = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        legacy_payload = {**payload, "doi": _capture_text(body.doi, 300).lower()}
        legacy_payload_sha256 = hashlib.sha256(
            json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        with db_session() as session:
            _capture_transaction_lock(
                session,
                ctx.org_id,
                f"capture:{body.capture_id}",
                *_capture_metadata_identity_keys(
                    doi_identity=clean_doi, canonical_url=canonical_url
                ),
            )
            if body.project_id is not None:
                project = session.get(Project, body.project_id)
                if project is None or project.org_id != ctx.org_id:
                    raise HTTPException(404, "project not found")
            receipt = session.scalar(
                select(BrowserCaptureReceiptRow).where(
                    BrowserCaptureReceiptRow.org_id == ctx.org_id,
                    BrowserCaptureReceiptRow.capture_id == body.capture_id,
                )
            )
            if receipt is not None:
                if receipt.payload_sha256 not in {
                    payload_sha256,
                    legacy_payload_sha256,
                }:
                    raise HTTPException(409, "capture_id was already used for different content")
                receipt.payload_sha256 = payload_sha256
                if receipt.document_id is None:
                    raise HTTPException(409, "the original captured citation no longer exists")
                existing = session.get(DocumentRow, receipt.document_id)
                if existing is None or existing.org_id != ctx.org_id:
                    raise HTTPException(409, "the original captured citation no longer exists")
                existing_work = session.get(WorkRow, existing.work_id)
                private_metadata = session.scalar(
                    select(BrowserCapturedPaperMetadataRow).where(
                        BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                        BrowserCapturedPaperMetadataRow.document_id == existing.id,
                    )
                )
                metadata_fields_added = (
                    _fill_capture_metadata(
                        private_metadata,
                        title=clean_title,
                        authors=clean_authors,
                        doi=clean_doi,
                        published_at=body.published_at,
                        description=str(payload["description"]),
                        source_url=source_url,
                        canonical_url=canonical_url,
                        provenance={
                            "captured_at": body.captured_at.isoformat(),
                            "extension_version": body.extension_version,
                            "metadata_fields": sorted(set(body.metadata_fields)),
                            "attachment": "existing_document"
                            if existing.storage_path
                            else "metadata_only",
                            "capture_id": body.capture_id,
                            "selected_excerpt": selected_excerpt,
                            "bibliographic": bibliographic_metadata,
                        },
                        author_limit=_MAX_CAPTURE_AUTHORS,
                    )
                    if private_metadata is not None
                    else []
                )
                response.status_code = 200
                return {
                    "capture_id": body.capture_id,
                    "status": "metadata_enriched" if metadata_fields_added else "already_saved",
                    "metadata_fields_added": metadata_fields_added,
                    "item": {
                        "id": existing.id,
                        "kind": "paper",
                        "title": private_metadata.title
                        if private_metadata
                        else existing_work.title
                        if existing_work
                        else clean_title,
                    },
                    "has_file": bool(existing.storage_path),
                    "warnings": [],
                }
            existing_document = _capture_identity_document(
                session,
                org_id=ctx.org_id,
                doi_identity=clean_doi,
                canonical_url_hash=canonical_url_hash,
            )
            created_document = existing_document is None
            work: WorkRow | None = (
                session.get(WorkRow, existing_document.work_id)
                if existing_document is not None
                else None
            )
            if work is None:
                synthetic_key = f"{ctx.org_id}:{clean_doi or canonical_url}"
                work_number = (
                    int(hashlib.sha256(synthetic_key.encode()).hexdigest()[:12], 16) % 10**12
                )
                work_id = f"W0{work_number:012d}"
                work = session.get(WorkRow, work_id)
                if work is None:
                    work = WorkRow(
                        id=work_id,
                        doi=None,
                        title="Captured paper citation",
                        payload={
                            "id": work_id,
                            "title": "Captured paper citation",
                            "source": "browser_capture",
                        },
                    )
                    session.add(work)
                    session.flush()
            if existing_document is None:
                existing_document = DocumentRow(
                    org_id=ctx.org_id,
                    run_id=None,
                    project_id=body.project_id,
                    work_id=work.id,
                    status="not_retrieved",
                    source="browser_capture",
                    legal_basis="user_supplied_link",
                    url=source_url,
                    byte_size=0,
                    text_status="not_retrieved",
                    reason="Metadata captured from a scholarly landing page; no PDF was uploaded.",
                )
                session.add(existing_document)
                session.flush()
            elif body.project_id is not None and existing_document.project_id is None:
                existing_document.project_id = body.project_id
            private_metadata = session.scalar(
                select(BrowserCapturedPaperMetadataRow).where(
                    BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                    BrowserCapturedPaperMetadataRow.document_id == existing_document.id,
                )
            )
            if private_metadata is None:
                work_payload = dict(work.payload or {})
                effective_title = work.title or ""
                if effective_title == "Captured paper citation":
                    effective_title = ""
                effective_doi = _capture_doi_identity(work.doi)
                private_metadata = BrowserCapturedPaperMetadataRow(
                    org_id=ctx.org_id,
                    user_id=ctx.user_id,
                    document_id=existing_document.id,
                    title=effective_title,
                    authors=list(work_payload.get("authors") or []),
                    doi=effective_doi,
                    doi_identity=effective_doi or clean_doi or None,
                    published_at=str(work.year) if work.year else None,
                    description=str(work_payload.get("abstract") or ""),
                    source_url=source_url,
                    canonical_url=canonical_url,
                    canonical_url_hash=canonical_url_hash,
                )
                session.add(private_metadata)
            metadata_fields_added = _fill_capture_metadata(
                private_metadata,
                title=clean_title,
                authors=clean_authors,
                doi=clean_doi,
                published_at=body.published_at,
                description=str(payload["description"]),
                source_url=source_url,
                canonical_url=canonical_url,
                provenance={
                    "captured_at": body.captured_at.isoformat(),
                    "extension_version": body.extension_version,
                    "metadata_fields": sorted(set(body.metadata_fields)),
                    "attachment": "metadata_only"
                    if not existing_document.storage_path
                    else "existing_document",
                    "capture_id": body.capture_id,
                    "selected_excerpt": selected_excerpt,
                    "bibliographic": bibliographic_metadata,
                },
                author_limit=_MAX_CAPTURE_AUTHORS,
            )
            session.add(
                BrowserCaptureReceiptRow(
                    org_id=ctx.org_id,
                    user_id=ctx.user_id,
                    capture_id=body.capture_id,
                    payload_sha256=payload_sha256,
                    document_id=existing_document.id,
                )
            )
            session.flush()
            if not created_document:
                response.status_code = 200
            return {
                "capture_id": body.capture_id,
                "status": "created"
                if created_document
                else "metadata_enriched"
                if metadata_fields_added
                else "already_saved",
                "metadata_fields_added": metadata_fields_added,
                "item": {
                    "id": existing_document.id,
                    "kind": "paper",
                    "title": private_metadata.title or clean_title,
                },
                "has_file": bool(existing_document.storage_path),
                "warnings": []
                if existing_document.storage_path
                else ["Saved as a paper citation without a PDF attachment."],
            }

    @router.post("/browser-capture/web", status_code=201)
    def capture_web_source(
        body: BrowserCaptureWebCreate,
        response: Response,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Persist one explicit metadata-only page capture from the extension."""
        source_url = _browser_capture_web_url(body.url)
        canonical_url = _browser_capture_web_url(body.canonical_url or body.url)
        metadata_fields = ["title"]
        if body.site_name.strip():
            metadata_fields.append("site_name")
        if body.description.strip():
            metadata_fields.append("description")
        if body.selected_excerpt.strip():
            metadata_fields.append("selected_excerpt")
        result = save_library_web_source(
            LibraryWebSourceCreate(
                capture_id=body.capture_id,
                url=source_url,
                canonical_url=canonical_url,
                title=body.title,
                site_name=body.site_name,
                description=body.description,
                selected_excerpt=body.selected_excerpt,
                source_kind="web",
                captured_at=body.captured_at,
                extension_version=body.extension_version,
                metadata_fields=metadata_fields,
            ),
            response,
            ctx,
        )
        result.pop("capture_id", None)
        return result

    return router

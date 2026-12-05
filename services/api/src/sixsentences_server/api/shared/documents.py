"""Documents helpers used by several services; they become service APIs once databases separate."""

import base64
import binascii
import hashlib
import json
import re
import shutil
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.upload import UploadError, ingest_document, is_verified_work_id
from sixsentences_server.api.shared.entitlements import _http_402, _require_storage
from sixsentences_server.api.shared.projects import _owned_project
from sixsentences_server.api.shared.runs import _attach_documents
from sixsentences_server.config import Settings, get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    BrowserCapturedPaperMetadataRow,
    BrowserCaptureReceiptRow,
    ChatMessageRow,
    DocumentAnnotationRow,
    DocumentRow,
    LibraryWebSourceRow,
    Org,
    Run,
    SourceRecordRow,
    WorkRow,
    WriterSourceRow,
    db_session,
)
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.core.entitlements import (
    EntitlementError,
    begin_ai_action,
    check_action_cost,
    consume_action_capacity,
    finish_ai_action,
    plan_for_org,
    question_cost,
    record_provider_cost,
)
from sixsentences_server.core.models import WorkRecord


def _remove_tree_missing_ok(path: Path) -> None:
    """Remove one artifact tree while still surfacing real storage errors."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return


def _cleanup_document_checksums(checksums: Iterable[str], settings: Settings | None = None) -> None:
    """Remove document derivatives only after their ledger deletion commits."""
    settings = settings or get_settings()
    for checksum in sorted(set(checksums)):
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            elif session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(session, 0, f"checksum:{checksum}")
            if session.scalar(
                select(func.count())
                .select_from(DocumentRow)
                .where(DocumentRow.checksum == checksum)
            ):
                continue
            (settings.documents_dir / "blobs" / checksum[:2] / checksum).unlink(missing_ok=True)
            (settings.documents_dir / "text" / f"{checksum}.txt").unlink(missing_ok=True)
            _remove_tree_missing_ok(
                settings.documents_dir / "translations" / checksum[:2] / checksum
            )


class DocumentCreate(BaseModel):
    """One user-supplied PDF: raw bytes (base64) or a public link to one."""

    url: str | None = Field(default=None, max_length=2000)
    filename: str = Field(default="", max_length=300)
    content_base64: str | None = Field(default=None, max_length=140000000)
    project_id: int | None = None


_LIBRARY_EXTRA_METADATA_FIELDS = (
    "pdf_url",
    "container_title",
    "volume",
    "issue",
    "pages",
    "publisher",
    "language",
    "license",
    "isbn",
    "issn",
    "arxiv_id",
    "keywords",
    "item_type",
    "subtitle",
    "short_title",
    "series_title",
    "series_number",
    "edition",
    "publisher_place",
    "accessed_at",
    "archive",
    "archive_location",
    "citation_key",
    "format",
    "call_number",
    "pmid",
    "pmcid",
    "extra",
    "selected_excerpt",
)


def _capture_year(published_at: str | None, fallback: int | None = None) -> int | None:
    """Parse a capture publication year without exposing malformed metadata."""
    prefix = published_at[:4] if published_at else ""
    return int(prefix) if prefix.isdigit() else fallback


def _capture_doi_identity(value: str | None) -> str:
    """Normalize a DOI only when it is suitable as a scholarly identity key."""
    normalized = unicodedata.normalize("NFKC", value or "").strip().lower()
    normalized = re.sub("^doi\\s*:\\s*", "", normalized)
    normalized = re.sub("^https?://(?:dx\\.)?doi\\.org/", "", normalized)
    normalized = normalized.strip().rstrip(".,;:")
    if re.fullmatch("10\\.\\d{4,9}/\\S+", normalized) is None:
        return ""
    arxiv = re.fullmatch("10\\.48550/arxiv\\.([^\\s]+)", normalized, re.I)
    if arxiv:
        arxiv_id = re.sub("v\\d+$", "", arxiv.group(1), flags=re.I)
        return f"10.48550/arxiv.{arxiv_id.lower()}"
    return normalized


_LIBRARY_PAPER_METADATA_LOCK = "0:library-paper-metadata"


def _merge_capture_authors(
    existing: list[str], incoming: list[str], *, max_authors: int | None = None
) -> tuple[list[str], bool]:
    """Keep reviewed order and append case-insensitively unique authors."""
    merged = list(existing)
    seen = {unicodedata.normalize("NFKC", author).casefold().strip() for author in merged}
    changed = False
    for author in incoming:
        if max_authors is not None and len(merged) >= max_authors:
            break
        identity = unicodedata.normalize("NFKC", author).casefold().strip()
        if identity and identity not in seen:
            merged.append(author)
            seen.add(identity)
            changed = True
    return (merged, changed)


def _fill_capture_metadata(
    row: BrowserCapturedPaperMetadataRow,
    *,
    title: str,
    authors: list[str],
    doi: str,
    published_at: str | None,
    description: str,
    source_url: str,
    canonical_url: str,
    provenance: Mapping[str, Any],
    pdf_checksum: str | None = None,
    author_limit: int | None = None,
) -> list[str]:
    """Fill missing org-private fields without replacing reviewed values."""
    added: list[str] = []
    existing_provenance = dict(row.provenance or {})
    manual_fields = set(existing_provenance.get("manual_fields") or [])
    scalar_values: tuple[tuple[str, Any], ...] = (
        ("title", title),
        ("doi", doi),
        ("published_at", published_at),
        ("description", description),
        ("source_url", source_url),
        ("canonical_url", canonical_url),
    )
    for field, incoming in scalar_values:
        manual_field = "abstract" if field == "description" else field
        if manual_field not in manual_fields and (not getattr(row, field)) and incoming:
            setattr(row, field, incoming)
            added.append(field)
    if "authors" not in manual_fields:
        merged_authors, authors_changed = _merge_capture_authors(
            list(row.authors or []), authors, max_authors=author_limit
        )
        if authors_changed:
            row.authors = merged_authors
            added.append("authors")
    doi_identity = _capture_doi_identity(row.doi if "doi" in manual_fields else row.doi or doi)
    if row.doi_identity is None and doi_identity:
        row.doi_identity = doi_identity
    if row.pdf_checksum is None and pdf_checksum:
        row.pdf_checksum = pdf_checksum
    merged_provenance = existing_provenance
    for key, value in provenance.items():
        if key == "bibliographic" and isinstance(value, Mapping):
            existing_bibliographic = dict(merged_provenance.get(key) or {})
            for bibliographic_key, bibliographic_value in value.items():
                if (
                    bibliographic_key not in manual_fields
                    and bibliographic_key not in existing_bibliographic
                    and (bibliographic_value not in (None, "", [], {}))
                ):
                    existing_bibliographic[bibliographic_key] = bibliographic_value
                    added.append(f"bibliographic.{bibliographic_key}")
            if existing_bibliographic:
                merged_provenance[key] = existing_bibliographic
            continue
        if key not in merged_provenance and value not in (None, "", [], {}):
            merged_provenance[key] = value
            added.append(f"provenance.{key}")
    if merged_provenance != (row.provenance or {}):
        row.provenance = merged_provenance
    return added


def _library_metadata_revision(
    metadata: Mapping[str, Any], field_provenance: Mapping[str, Any]
) -> str:
    payload = json.dumps(
        {"metadata": metadata, "field_provenance": field_provenance},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _library_web_source_metadata(row: LibraryWebSourceRow) -> dict[str, Any]:
    """Return one versioned web-source snapshot from its bounded ledger fields."""
    provenance = dict(row.provenance or {})
    bibliographic = dict(provenance.get("bibliographic") or {})
    recorded_provenance = dict(provenance.get("field_provenance") or {})
    manual_fields = set(provenance.get("manual_fields") or [])
    metadata: dict[str, Any] = {
        "title": row.title or None,
        "authors": list(row.authors or []),
        "abstract": row.description or None,
        "published_at": row.published_at,
        "year": _capture_year(row.published_at),
        "doi": _capture_doi_identity(row.doi) or row.doi or None,
        "source_url": row.original_url or None,
        "canonical_url": None
        if row.canonical_url.startswith("library:web-source:")
        else row.canonical_url or None,
        "site_name": row.site_name or None,
        "selected_excerpt": row.selected_excerpt or None,
        "source_kind": row.source_kind,
    }
    for field in _LIBRARY_EXTRA_METADATA_FIELDS:
        if field != "selected_excerpt":
            metadata[field] = bibliographic.get(field)
    field_provenance: dict[str, dict[str, Any] | None] = {}
    for field, value in metadata.items():
        source = dict(recorded_provenance.get(field) or {})
        field_provenance[field] = (
            {
                "source": source.get("source")
                or ("user" if field in manual_fields else "browser_capture"),
                "updated_at": source.get("updated_at")
                or provenance.get("captured_at")
                or row.created_at.isoformat(),
            }
            if value not in (None, "", []) or field in manual_fields
            else None
        )
    return {
        "metadata": metadata,
        "field_provenance": field_provenance,
        "revision": _library_metadata_revision(metadata, field_provenance),
    }


def _capture_identity_document(
    session: Session,
    *,
    org_id: int,
    doi_identity: str,
    canonical_url_hash: str,
    checksum: str | None = None,
    library_only: bool = True,
) -> DocumentRow | None:
    """Return one deterministic org-local Library original for a strong identity."""
    matches: list[dict[int, DocumentRow]] = []

    def metadata_matches(predicate: Any) -> dict[int, DocumentRow]:
        conditions: list[Any] = [
            DocumentRow.org_id == org_id,
            BrowserCapturedPaperMetadataRow.org_id == org_id,
            predicate,
        ]
        if library_only:
            conditions.append(DocumentRow.run_id.is_(None))
        return {
            document.id: document
            for document in session.scalars(
                select(DocumentRow)
                .join(
                    BrowserCapturedPaperMetadataRow,
                    BrowserCapturedPaperMetadataRow.document_id == DocumentRow.id,
                )
                .where(*conditions)
            ).all()
        }

    if canonical_url_hash:
        canonical_matches = metadata_matches(
            BrowserCapturedPaperMetadataRow.canonical_url_hash == canonical_url_hash
        )
        if canonical_matches:
            matches.append(canonical_matches)
    if checksum:
        checksum_conditions: list[Any] = [
            DocumentRow.org_id == org_id,
            DocumentRow.checksum == checksum,
        ]
        if library_only:
            checksum_conditions.append(DocumentRow.run_id.is_(None))
        checksum_matches = {
            document.id: document
            for document in session.scalars(select(DocumentRow).where(*checksum_conditions)).all()
        }
        if checksum_matches:
            matches.append(checksum_matches)
    if doi_identity:
        doi_matches = metadata_matches(BrowserCapturedPaperMetadataRow.doi_identity == doi_identity)
        work_conditions: list[Any] = [DocumentRow.org_id == org_id]
        if library_only:
            work_conditions.append(DocumentRow.run_id.is_(None))
        for document, work_doi in session.execute(
            select(DocumentRow, WorkRow.doi)
            .join(WorkRow, WorkRow.id == DocumentRow.work_id)
            .where(*work_conditions)
        ).all():
            if _capture_doi_identity(work_doi) == doi_identity:
                doi_matches[document.id] = document
        if doi_matches:
            matches.append(doi_matches)
    if not matches:
        return None
    candidate_ids = set(matches[0])
    for identity_matches in matches[1:]:
        candidate_ids &= set(identity_matches)
    if not candidate_ids:
        raise HTTPException(409, "captured paper identities point to different Library papers")
    candidates = {
        document_id: next(group[document_id] for group in matches if document_id in group)
        for document_id in candidate_ids
    }
    return min(candidates.values(), key=lambda row: (not bool(row.storage_path), row.id))


def _capture_checksum_document(
    session: Session, *, org_id: int, checksum: str
) -> DocumentRow | None:
    return session.scalar(
        select(DocumentRow)
        .where(
            DocumentRow.org_id == org_id,
            DocumentRow.checksum == checksum,
            DocumentRow.storage_path.is_not(None),
        )
        .order_by(DocumentRow.run_id.is_(None).desc(), DocumentRow.id)
    )


def _effective_document_doi(session: Session, document: DocumentRow) -> str:
    metadata = session.scalar(
        select(BrowserCapturedPaperMetadataRow).where(
            BrowserCapturedPaperMetadataRow.org_id == document.org_id,
            BrowserCapturedPaperMetadataRow.document_id == document.id,
        )
    )
    if metadata is not None and metadata.doi:
        return _capture_doi_identity(metadata.doi)
    work = session.get(WorkRow, document.work_id)
    return _capture_doi_identity(work.doi if work is not None else "")


def _capture_merge_metadata(
    session: Session, document: DocumentRow
) -> BrowserCapturedPaperMetadataRow:
    """Return a private overlay suitable for retaining merge audit details."""
    existing = session.scalar(
        select(BrowserCapturedPaperMetadataRow).where(
            BrowserCapturedPaperMetadataRow.org_id == document.org_id,
            BrowserCapturedPaperMetadataRow.document_id == document.id,
        )
    )
    if existing is not None:
        return existing
    work = session.get(WorkRow, document.work_id)
    payload = dict(work.payload or {}) if work is not None else {}
    canonical_url = document.url or f"library:document:{document.id}"
    row = BrowserCapturedPaperMetadataRow(
        org_id=document.org_id,
        user_id=None,
        document_id=document.id,
        title=work.title if work is not None else "",
        authors=list(payload.get("authors") or []),
        doi=_capture_doi_identity(work.doi if work is not None else ""),
        doi_identity=None,
        published_at=str(work.year) if work is not None and work.year else None,
        description=str(payload.get("abstract") or ""),
        source_url=document.url or "",
        canonical_url=canonical_url,
        canonical_url_hash=hashlib.sha256(
            f"merge:{document.org_id}:{document.id}:{canonical_url}".encode()
        ).hexdigest(),
        pdf_checksum=None,
        provenance={},
    )
    session.add(row)
    session.flush()
    return row


def _ensure_capture_library_original(session: Session, document: DocumentRow) -> DocumentRow:
    """Clone a run ledger row before Browser Capture claims durable ownership."""
    if document.run_id is None:
        return document
    captured = session.scalar(
        select(BrowserCapturedPaperMetadataRow).where(
            BrowserCapturedPaperMetadataRow.org_id == document.org_id,
            BrowserCapturedPaperMetadataRow.document_id == document.id,
        )
    )
    existing: DocumentRow | None = None
    if document.checksum:
        existing = session.scalar(
            select(DocumentRow)
            .where(
                DocumentRow.org_id == document.org_id,
                DocumentRow.run_id.is_(None),
                DocumentRow.checksum == document.checksum,
                DocumentRow.storage_path.is_not(None),
            )
            .order_by(DocumentRow.id)
        )
    if existing is None and captured is not None:
        existing = _capture_identity_document(
            session,
            org_id=document.org_id,
            doi_identity=_capture_doi_identity(captured.doi),
            canonical_url_hash=captured.canonical_url_hash,
        )
    if existing is None:
        existing = DocumentRow(
            org_id=document.org_id,
            run_id=None,
            project_id=document.project_id,
            folder=document.folder,
            work_id=document.work_id,
            status=document.status,
            source=document.source,
            legal_basis=document.legal_basis,
            license=document.license,
            version=document.version,
            url=document.url,
            content_type=document.content_type,
            checksum=document.checksum,
            byte_size=document.byte_size,
            storage_path=document.storage_path,
            text_status=document.text_status,
            reason=document.reason,
            retrieved_at=document.retrieved_at,
        )
        session.add(existing)
        session.flush()
    session.execute(
        update(BrowserCaptureReceiptRow)
        .where(
            BrowserCaptureReceiptRow.org_id == document.org_id,
            BrowserCaptureReceiptRow.document_id == document.id,
        )
        .values(document_id=existing.id)
    )
    if captured is not None:
        source_title = captured.title
        source_authors = list(captured.authors or [])
        source_doi = captured.doi
        source_published_at = captured.published_at
        source_description = captured.description
        source_url = captured.source_url
        source_canonical_url = captured.canonical_url
        source_canonical_hash = captured.canonical_url_hash
        source_provenance = dict(captured.provenance or {})
        captured.canonical_url_hash = hashlib.sha256(
            f"run:{document.run_id}:{document.id}:{captured.canonical_url}".encode()
        ).hexdigest()
        captured.doi_identity = None
        captured.pdf_checksum = None
        captured.provenance = {
            **dict(captured.provenance or {}),
            "library_document_id": existing.id,
        }
        session.flush()
        target_metadata = _capture_merge_metadata(session, existing)
        if target_metadata.canonical_url.startswith("library:document:"):
            target_metadata.canonical_url = source_canonical_url
            target_metadata.canonical_url_hash = source_canonical_hash
        _fill_capture_metadata(
            target_metadata,
            title=source_title,
            authors=source_authors,
            doi=source_doi,
            published_at=source_published_at,
            description=source_description,
            source_url=source_url,
            canonical_url=source_canonical_url,
            provenance=source_provenance,
            pdf_checksum=existing.checksum,
        )
        session.flush()
    return existing


def _merge_capture_library_documents(
    session: Session, *, winner: DocumentRow, loser: DocumentRow, org_id: int
) -> None:
    """Retarget document references before removing one redundant Library row."""
    if winner.id == loser.id:
        return
    if winner.storage_path and loser.storage_path and (winner.checksum != loser.checksum):
        raise HTTPException(409, "captured paper identity conflicts with two different stored PDFs")
    if winner.project_id is None and loser.project_id is not None:
        winner.project_id = loser.project_id
    if not winner.folder and loser.folder:
        winner.folder = loser.folder
    session.execute(
        update(BrowserCaptureReceiptRow)
        .where(
            BrowserCaptureReceiptRow.org_id == org_id,
            BrowserCaptureReceiptRow.document_id == loser.id,
        )
        .values(document_id=winner.id)
    )
    writer_conflicts = select(WriterSourceRow.document_id).where(
        WriterSourceRow.org_id == org_id,
        WriterSourceRow.source_document_id == winner.id,
    )
    session.execute(
        update(WriterSourceRow)
        .where(
            WriterSourceRow.org_id == org_id,
            WriterSourceRow.source_document_id == loser.id,
            WriterSourceRow.document_id.in_(writer_conflicts),
        )
        .values(source_document_id=None)
    )
    session.execute(
        update(WriterSourceRow)
        .where(
            WriterSourceRow.org_id == org_id,
            WriterSourceRow.source_document_id == loser.id,
        )
        .values(source_document_id=winner.id)
    )
    session.execute(
        update(DocumentAnnotationRow)
        .where(
            DocumentAnnotationRow.org_id == org_id,
            DocumentAnnotationRow.document_id == loser.id,
        )
        .values(document_id=winner.id)
    )
    loser_metadata = session.scalar(
        select(BrowserCapturedPaperMetadataRow).where(
            BrowserCapturedPaperMetadataRow.org_id == org_id,
            BrowserCapturedPaperMetadataRow.document_id == loser.id,
        )
    )
    winner_metadata = session.scalar(
        select(BrowserCapturedPaperMetadataRow).where(
            BrowserCapturedPaperMetadataRow.org_id == org_id,
            BrowserCapturedPaperMetadataRow.document_id == winner.id,
        )
    )
    loser_provenance = dict(loser_metadata.provenance or {}) if loser_metadata else {}
    if loser.project_id is not None and loser.project_id != winner.project_id:
        loser_provenance.setdefault("merged_project_id", loser.project_id)
    if loser.folder and loser.folder != winner.folder:
        loser_provenance.setdefault("merged_folder", loser.folder)
    if loser_provenance and winner_metadata is None and (loser_metadata is None):
        winner_metadata = _capture_merge_metadata(session, winner)
    if loser_metadata is not None:
        if winner_metadata is None:
            loser_metadata.document_id = winner.id
            loser_metadata.provenance = loser_provenance
        else:
            _fill_capture_metadata(
                winner_metadata,
                title=loser_metadata.title,
                authors=list(loser_metadata.authors or []),
                doi=loser_metadata.doi,
                published_at=loser_metadata.published_at,
                description=loser_metadata.description,
                source_url=loser_metadata.source_url,
                canonical_url=loser_metadata.canonical_url,
                provenance=loser_provenance,
                pdf_checksum=winner.checksum,
            )
            session.delete(loser_metadata)
    elif winner_metadata is not None and loser_provenance:
        winner_metadata.provenance = {
            **dict(winner_metadata.provenance or {}),
            **{
                key: value
                for key, value in loser_provenance.items()
                if key not in (winner_metadata.provenance or {})
            },
        }
    session.delete(loser)
    session.flush()


def _capture_transaction_lock(session: Session, org_id: int, *keys: str) -> None:
    """Serialize capture dedupe keys in the database, never in one process.

    PDF blobs are content-addressed in one shared store, so checksum locks are
    global. DOI, URL and receipt identities remain tenant-namespaced.
    """
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        connection = session.connection()
        raw_connection = connection.connection.driver_connection
        if not bool(getattr(raw_connection, "in_transaction", False)):
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        return
    if dialect != "postgresql":
        return
    for key in sorted(set(keys)):
        lock_org_id = 0 if key.startswith("checksum:") else org_id
        value = int(hashlib.sha256(f"{lock_org_id}:{key}".encode()).hexdigest()[:16], 16)
        if value >= 2**63:
            value -= 2**64
        session.execute(
            sql_text("SELECT pg_advisory_xact_lock(:capture_lock)"),
            {"capture_lock": value},
        )


def _ingest_request(
    body: DocumentCreate,
    ctx: AuthContext,
    run_id: int | None,
    *,
    private_metadata: bool = False,
    predecoded_content: bytes | None = None,
) -> dict[str, Any]:
    content = predecoded_content
    if content is None and body.content_base64:
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "content_base64 is not valid base64") from exc
    if content is None and (not body.url):
        raise HTTPException(422, "provide content_base64 or a url")
    with db_session() as session:
        if (
            content is not None
            and content[:5] == b"%PDF-"
            and (session.get_bind().dialect.name == "sqlite")
        ):
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        project = (
            _owned_project(session, body.project_id, ctx) if body.project_id is not None else None
        )
        org = session.get(Org, ctx.org_id)
        assert org is not None
        if content is not None and content[:5] == b"%PDF-":
            checksum = hashlib.sha256(content).hexdigest()
            if session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(session, ctx.org_id, f"checksum:{checksum}")
            existing = _capture_checksum_document(session, org_id=ctx.org_id, checksum=checksum)
            if existing is not None and run_id is None:
                _ensure_capture_library_original(session, existing)
            _require_storage(session, ctx, len(content), document_checksum=checksum)
        vision_action = None
        vision_units = 0
        if content is not None and content[:5] != b"%PDF-":
            vision_units = question_cost(plan=plan_for_org(org))
            try:
                vision_action = begin_ai_action(
                    session,
                    org,
                    action="document_vision",
                    resource_type="document_upload",
                    resource_id=body.filename or "image",
                    run_id=run_id,
                    reserve_credits=vision_units,
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc

        def guard_vision(projected_cost_usd: float) -> None:
            if vision_action is not None:
                check_action_cost(session, vision_action.action_id, projected_cost_usd)

        def record_vision_cost(task: str, model: str, cost_usd: float, source: str) -> None:
            if vision_action is None:
                return
            record_provider_cost(
                session,
                org_id=ctx.org_id,
                action_id=vision_action.action_id,
                resource_type="document_upload",
                resource_id=body.filename or "image",
                run_id=run_id,
                task=task,
                provider="google",
                model=model,
                cost_usd=cost_usd,
                cost_source=source,
            )

        def check_document_storage(byte_size: int, checksum: str) -> None:
            _require_storage(session, ctx, byte_size, document_checksum=checksum)

        reused_existing = False
        metadata_placeholder_id: int | None = None
        upload_warning_codes: list[str] = []
        upload_metadata_fields_added: list[str] = []

        def ensure_verified_work(record: WorkRecord) -> WorkRow | None:
            if not is_verified_work_id(record.id):
                return None
            work = session.get(WorkRow, record.id)
            if work is None:
                work = WorkRow(
                    id=record.id,
                    doi=record.doi,
                    title=record.title,
                    year=record.year,
                    payload=record.model_dump(mode="json"),
                )
                session.add(work)
                session.flush()
                return work
            payload = dict(work.payload or {})
            if not work.title and record.title:
                work.title = record.title
            if not work.doi and record.doi:
                work.doi = record.doi
            if work.year is None and record.year is not None:
                work.year = record.year
            existing_authors = list(payload.get("authors") or [])
            merged_authors, authors_changed = _merge_capture_authors(
                existing_authors, list(record.authors)
            )
            if authors_changed:
                payload["authors"] = merged_authors
            if not payload.get("abstract") and record.abstract:
                payload["abstract"] = record.abstract
            for key, value in record.model_dump(mode="json").items():
                if key not in payload and value not in (None, "", [], {}):
                    payload[key] = value
            work.payload = payload
            return work

        def promote_document_work(
            document: DocumentRow, record: WorkRecord, identity_kind: str | None
        ) -> None:
            if identity_kind not in {"doi", "arxiv"}:
                return
            verified = ensure_verified_work(record)
            if verified is None or document.work_id == verified.id:
                return
            old_work_id = document.work_id
            sibling_conditions = [
                DocumentRow.org_id == ctx.org_id,
                DocumentRow.work_id == old_work_id,
            ]
            if document.checksum:
                sibling_conditions.append(DocumentRow.checksum == document.checksum)
            siblings = list(session.scalars(select(DocumentRow).where(*sibling_conditions)).all())
            run_ids = {row.run_id for row in siblings if row.run_id is not None}
            for sibling in siblings or [document]:
                sibling.work_id = verified.id
            if run_ids:
                session.execute(
                    update(SourceRecordRow)
                    .where(
                        SourceRecordRow.org_id == ctx.org_id,
                        SourceRecordRow.run_id.in_(run_ids),
                        SourceRecordRow.work_id == old_work_id,
                    )
                    .values(work_id=verified.id)
                )

        def find_existing_document(
            record: WorkRecord, checksum: str, identity_kind: str | None
        ) -> DocumentRow | None:
            nonlocal metadata_placeholder_id, reused_existing
            nonlocal upload_metadata_fields_added
            strong_resolution = identity_kind in {"doi", "arxiv"}
            doi_identity = _capture_doi_identity(record.doi) if strong_resolution else ""
            lock_keys = [_LIBRARY_PAPER_METADATA_LOCK, f"checksum:{checksum}"]
            if doi_identity:
                lock_keys.append(f"doi:{doi_identity}")
            if identity_kind in {"doi", "arxiv"} and is_verified_work_id(record.id):
                lock_keys.append(f"work:{record.id}")
            if session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(session, ctx.org_id, *lock_keys)
            existing = _capture_checksum_document(session, org_id=ctx.org_id, checksum=checksum)
            checksum_existing = existing
            if existing is not None and existing.run_id is not None:
                existing = _ensure_capture_library_original(session, existing)
                checksum_existing = existing
            identity_existing = None
            if doi_identity:
                identity_existing = _capture_identity_document(
                    session,
                    org_id=ctx.org_id,
                    doi_identity=doi_identity,
                    canonical_url_hash="",
                    library_only=False,
                )
                if identity_existing is not None and identity_existing.run_id is not None:
                    identity_existing = _ensure_capture_library_original(session, identity_existing)
            if (
                checksum_existing is not None
                and identity_existing is not None
                and (checksum_existing.id != identity_existing.id)
            ):
                checksum_doi = _effective_document_doi(session, checksum_existing)
                if checksum_doi and checksum_doi != doi_identity:
                    upload_warning_codes.append("conflicting_doi_for_identical_pdf")
                elif identity_existing.storage_path is None:
                    _merge_capture_library_documents(
                        session,
                        winner=checksum_existing,
                        loser=identity_existing,
                        org_id=ctx.org_id,
                    )
                elif not checksum_doi:
                    raise HTTPException(
                        409,
                        "PDF checksum and verified DOI identify different Library papers",
                    )
                else:
                    existing = identity_existing
                    upload_warning_codes.append("different_pdf_same_identity")
                if existing is not identity_existing:
                    existing = checksum_existing
            elif checksum_existing is not None:
                existing = checksum_existing
            elif identity_existing is not None:
                existing = identity_existing
            if existing is None and strong_resolution and is_verified_work_id(record.id):
                existing = session.scalar(
                    select(DocumentRow)
                    .where(
                        DocumentRow.org_id == ctx.org_id,
                        DocumentRow.work_id == record.id,
                        DocumentRow.storage_path.is_not(None),
                    )
                    .order_by(DocumentRow.run_id.is_(None).desc(), DocumentRow.id)
                )
                if existing is not None and existing.run_id is not None:
                    existing = _ensure_capture_library_original(session, existing)
            if existing is not None:
                verified_work = ensure_verified_work(record)
                overlay = session.scalar(
                    select(BrowserCapturedPaperMetadataRow).where(
                        BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                        BrowserCapturedPaperMetadataRow.document_id == existing.id,
                    )
                )
                if overlay is not None:
                    upload_metadata_fields_added.extend(
                        _fill_capture_metadata(
                            overlay,
                            title=record.title,
                            authors=list(record.authors),
                            doi=_capture_doi_identity(record.doi),
                            published_at=str(record.year) if record.year else None,
                            description=record.abstract or "",
                            source_url=existing.url or overlay.source_url,
                            canonical_url=overlay.canonical_url,
                            provenance={"metadata_enriched_from": "verified_upload"},
                            pdf_checksum=existing.checksum,
                        )
                    )
                elif verified_work is not None and (
                    existing.checksum != checksum or upload_warning_codes
                ):
                    overlay = _capture_merge_metadata(session, existing)
                if (
                    overlay is not None
                    and existing.storage_path
                    and (existing.checksum != checksum)
                    and doi_identity
                ):
                    provenance = dict(overlay.provenance or {})
                    alternatives = list(provenance.get("alternative_attachments_observed") or [])
                    alternative = {
                        "checksum": checksum,
                        "source_url": body.url or "",
                        "pdf_url": body.url or "",
                        "captured_at": datetime.now(UTC).isoformat(),
                        "stored": False,
                    }
                    if not any(item.get("checksum") == checksum for item in alternatives):
                        alternatives.append(alternative)
                        provenance["alternative_attachments_observed"] = alternatives[-20:]
                        overlay.provenance = provenance
                        upload_metadata_fields_added.append(
                            "provenance.alternative_attachments_observed"
                        )
                    upload_warning_codes.append("different_pdf_same_identity")
                if "conflicting_doi_for_identical_pdf" not in upload_warning_codes:
                    promote_document_work(existing, record, identity_kind)
                if existing.storage_path is None:
                    metadata_placeholder_id = existing.id
                    existing = None
            reused_existing = existing is not None
            return existing

        try:
            doc = ingest_document(
                session,
                org_id=ctx.org_id,
                run_id=None,
                content=content,
                url=body.url,
                filename=body.filename,
                storage_check=check_document_storage,
                provider_cost_guard=guard_vision,
                provider_cost_sink=record_vision_cost,
                private_metadata=private_metadata,
                existing_document=find_existing_document,
            )
        except UploadError as exc:
            if vision_action is not None:
                finish_ai_action(session, vision_action.action_id, status="failed")
            raise HTTPException(422, str(exc)) from exc
        if metadata_placeholder_id is not None and doc.id != metadata_placeholder_id:
            placeholder = session.get(DocumentRow, metadata_placeholder_id)
            if placeholder is None or placeholder.org_id != ctx.org_id:
                raise HTTPException(409, "paper metadata placeholder was lost")
            placeholder.status = doc.status
            placeholder.work_id = doc.work_id
            placeholder.source = doc.source
            placeholder.legal_basis = doc.legal_basis
            placeholder.license = doc.license
            placeholder.version = doc.version
            placeholder.content_type = doc.content_type
            placeholder.checksum = doc.checksum
            placeholder.byte_size = doc.byte_size
            placeholder.storage_path = doc.storage_path
            placeholder.text_status = doc.text_status
            placeholder.reason = doc.reason
            placeholder.retrieved_at = doc.retrieved_at
            session.delete(doc)
            session.flush()
            doc = placeholder
        if vision_action is not None:
            vision_action.resource_id = str(doc.id)
            consume_action_capacity(
                session,
                org,
                action_id=vision_action.action_id,
                credits=vision_units,
                action="document_vision",
                run_id=run_id,
            )
            finish_ai_action(session, vision_action.action_id)
        if run_id is not None and doc.run_id != run_id:
            _attach_documents(session, ctx, run_id, [doc.id])
            run_doc = session.scalar(
                select(DocumentRow)
                .where(
                    DocumentRow.org_id == ctx.org_id,
                    DocumentRow.run_id == run_id,
                    DocumentRow.work_id == doc.work_id,
                )
                .order_by(DocumentRow.id.desc())
            )
            assert run_doc is not None
            doc = run_doc
        if project is not None and doc.project_id is None:
            doc.project_id = project.id
        work = session.get(WorkRow, doc.work_id)
        title = work.title if work else body.filename or "Uploaded document"
        if run_id is not None:
            session.add(
                ChatMessageRow(
                    org_id=ctx.org_id,
                    run_id=run_id,
                    role="tool",
                    content=f"Attached {title[:70]}",
                    payload={
                        "tool": "add_document",
                        "query": body.filename or (body.url or ""),
                        "reason": "the user attached a document",
                        "results": [
                            {
                                "id": doc.work_id,
                                "title": title,
                                "verified": is_verified_work_id(doc.work_id),
                            }
                        ],
                        "document_id": doc.id,
                    },
                )
            )
        return {
            "id": doc.id,
            "run_id": doc.run_id,
            "work_id": doc.work_id,
            "title": title,
            "verified": is_verified_work_id(doc.work_id),
            "text_status": doc.text_status,
            "byte_size": doc.byte_size,
            "deduplicated": reused_existing,
            "metadata_fields_added": sorted(set(upload_metadata_fields_added)),
            "warnings": sorted(set(upload_warning_codes)),
        }


def _owned_document(session: Session, document_id: int, ctx: AuthContext) -> DocumentRow:
    doc = session.get(DocumentRow, document_id)
    if doc is None or doc.org_id != ctx.org_id:
        raise HTTPException(404, "document not found")
    if doc.run_id is not None:
        run = session.get(Run, doc.run_id)
        if run is None or not _run_visible_to_user(run, ctx.user_id):
            raise HTTPException(404, "document not found")
    return doc


def _library_web_source_json(row: LibraryWebSourceRow) -> dict[str, Any]:
    provenance = dict(row.provenance or {})
    snapshot = _library_web_source_metadata(row)
    return {
        "id": row.public_id,
        "title": row.title,
        "url": row.original_url,
        "canonical_url": snapshot["metadata"]["canonical_url"] or "",
        "site_name": row.site_name,
        "authors": list(row.authors or []),
        "published_at": row.published_at,
        "description": row.description,
        "selected_excerpt": row.selected_excerpt,
        "source_kind": row.source_kind,
        "doi": row.doi,
        "project_id": row.project_id,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "metadata": snapshot["metadata"],
        "metadata_revision": snapshot["revision"],
        "metadata_provenance": snapshot["field_provenance"],
        "provenance": {
            "captured_at": provenance.get("captured_at"),
            "extension_version": provenance.get("extension_version"),
            "metadata_fields": list(provenance.get("metadata_fields") or []),
            "bibliographic": dict(provenance.get("bibliographic") or {}),
        },
    }

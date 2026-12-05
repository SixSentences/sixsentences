"""Library service: documents routes (8 operations under /documents, /orgs)."""

import base64
import binascii
import hashlib
import re
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.store import LocalDocumentStore
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.library.helpers import (
    _LIBRARY_MISSING,
    LibraryPaperMetadataFields,
    _capture_arxiv_id,
    _capture_canonical_hash,
    _capture_metadata_identity_keys,
    _capture_paper_identity_url,
    _capture_text,
    _library_component_metadata,
    _library_document_components,
    _original_capture_url,
    _remove_document_blobs,
)
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.data import _figure_json, _figure_path
from sixsentences_server.api.shared.documents import (
    _LIBRARY_PAPER_METADATA_LOCK,
    DocumentCreate,
    _capture_doi_identity,
    _capture_merge_metadata,
    _capture_transaction_lock,
    _ingest_request,
    _merge_capture_authors,
    _owned_document,
)
from sixsentences_server.api.shared.entitlements import _require_storage
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    BrowserCapturedPaperMetadataRow,
    BrowserCaptureReceiptRow,
    DocumentAnnotationRow,
    DocumentRow,
    FigureRow,
    PaperEnrichmentRow,
    Project,
    Run,
    WorkRow,
    WriterSourceRow,
    db_session,
)
from sixsentences_server.core.db import companion_paper_run_owner as _companion_paper_run_owner
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.core.uploads import UnsafeImageError, decode_image
from sixsentences_server.jobs import cancel_paper_enrichment_jobs


class DocumentPatch(BaseModel):
    project_id: int | None = None
    folder: str | None = Field(default=None, max_length=120)


class LibraryPaperMetadataPatch(BaseModel):
    """Optimistic metadata mutation with unambiguous fill/edit semantics."""

    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(min_length=71, max_length=71, pattern="^sha256:[a-f0-9]{64}$")
    mode: Literal["fill_missing", "edit"]
    metadata: LibraryPaperMetadataFields


class DocumentBulkDelete(BaseModel):
    document_ids: list[int] = Field(min_length=1, max_length=100)


class DocumentFigureCreate(BaseModel):
    page: int = Field(ge=1, le=2000)
    image_base64: str = Field(max_length=16000000)
    caption: str = Field(default="", max_length=2000)
    source_label: str = Field(default="", max_length=500)


def _delete_library_document_rows(
    session: Session, document_ids: list[int], ctx: AuthContext
) -> tuple[int, list[str]]:
    """Delete selected logical Library papers and return unreferenced blobs."""
    requested_ids = list(dict.fromkeys(document_ids))
    requested = list(
        session.scalars(
            select(DocumentRow).where(
                DocumentRow.id.in_(requested_ids), DocumentRow.org_id == ctx.org_id
            )
        ).all()
    )
    if len(requested) != len(requested_ids):
        raise HTTPException(404, "one or more Library papers were not found")
    org_documents = list(
        session.scalars(select(DocumentRow).where(DocumentRow.org_id == ctx.org_id)).all()
    )
    metadata_by_document = {
        row.document_id: row
        for row in session.scalars(
            select(BrowserCapturedPaperMetadataRow).where(
                BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                BrowserCapturedPaperMetadataRow.document_id.in_(
                    [document.id for document in org_documents]
                ),
            )
        ).all()
    }
    works = {
        row.id: row
        for row in session.scalars(
            select(WorkRow).where(WorkRow.id.in_([document.work_id for document in org_documents]))
        ).all()
    }
    documents_by_identity: dict[str, set[int]] = {}
    identities_by_document: dict[int, set[str]] = {}
    for document in org_documents:
        metadata = metadata_by_document.get(document.id)
        work = works.get(document.work_id)
        doi_identity = _capture_doi_identity(
            metadata.doi
            if metadata is not None and metadata.doi
            else work.doi
            if work is not None
            else ""
        )
        identities = {
            identity
            for identity in (
                f"checksum:{document.checksum}" if document.checksum else "",
                f"doi:{doi_identity}" if doi_identity else "",
                f"canonical:{metadata.canonical_url_hash}"
                if metadata is not None and metadata.canonical_url_hash
                else "",
            )
            if identity
        }
        identities_by_document[document.id] = identities
        for identity in identities:
            documents_by_identity.setdefault(identity, set()).add(document.id)
    component_ids: set[int] = set()
    documents_by_id = {document.id: document for document in org_documents}
    for requested_id in requested_ids:
        requested_component = {requested_id}
        pending = [requested_id]
        seen_identities: set[str] = set()
        while pending:
            document_id = pending.pop()
            for identity in identities_by_document.get(document_id, set()):
                if identity in seen_identities:
                    continue
                seen_identities.add(identity)
                for sibling_id in documents_by_identity.get(identity, set()):
                    if sibling_id not in requested_component:
                        requested_component.add(sibling_id)
                        pending.append(sibling_id)
        if not any(
            documents_by_id[document_id].run_id is None for document_id in requested_component
        ):
            raise HTTPException(404, "Library paper was not found")
        component_ids.update(requested_component)
    rows = {row.id: row for row in org_documents if row.id in component_ids and row.run_id is None}
    for row in org_documents:
        if row.id in component_ids and row.run_id is not None:
            row.library_suppressed = True
    checksums = {row.checksum for row in rows.values() if row.checksum}
    delete_ids = list(rows)
    if delete_ids:
        enrichments = list(
            session.scalars(
                select(PaperEnrichmentRow).where(
                    PaperEnrichmentRow.org_id == ctx.org_id,
                    PaperEnrichmentRow.document_id.in_(delete_ids),
                )
            ).all()
        )
        cancel_paper_enrichment_jobs(session, [row.id for row in enrichments])
        session.execute(
            delete(PaperEnrichmentRow).where(
                PaperEnrichmentRow.org_id == ctx.org_id,
                PaperEnrichmentRow.document_id.in_(delete_ids),
            )
        )
        session.execute(
            delete(BrowserCaptureReceiptRow).where(
                BrowserCaptureReceiptRow.org_id == ctx.org_id,
                BrowserCaptureReceiptRow.document_id.in_(delete_ids),
            )
        )
        session.execute(
            delete(BrowserCapturedPaperMetadataRow).where(
                BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                BrowserCapturedPaperMetadataRow.document_id.in_(delete_ids),
            )
        )
        session.execute(
            update(WriterSourceRow)
            .where(
                WriterSourceRow.org_id == ctx.org_id,
                WriterSourceRow.source_document_id.in_(delete_ids),
            )
            .values(source_document_id=None)
        )
        session.execute(
            delete(DocumentAnnotationRow).where(
                DocumentAnnotationRow.org_id == ctx.org_id,
                DocumentAnnotationRow.document_id.in_(delete_ids),
            )
        )
    for row in rows.values():
        session.delete(row)
    session.flush()
    removable: list[str] = []
    for checksum in checksums:
        remaining = (
            session.scalar(
                select(func.count())
                .select_from(DocumentRow)
                .where(DocumentRow.checksum == checksum)
            )
            or 0
        )
        if remaining == 0:
            removable.append(checksum)
    return (len(rows), removable)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the documents routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/orgs/current/documents", status_code=201)
    def upload_document(
        body: DocumentCreate, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Ingest a PDF (file or public link) before a run exists — attach it
        via `document_ids` when creating the run."""
        return _ingest_request(body, ctx, None)

    @router.get("/documents/{document_id}/file")
    def get_document_file(document_id: int, ctx: AuthContext = Depends(require_auth)) -> Response:
        """Stream a stored document (the PDF the in-app reader displays)."""
        with db_session() as session:
            doc = _owned_document(session, document_id, ctx)
            if not doc.checksum:
                raise HTTPException(404, "this ledger entry has no stored file")
            content = LocalDocumentStore(get_settings().documents_dir).get(doc.checksum)
            if content is None:
                raise HTTPException(404, "stored file is missing")
            return Response(
                content=content,
                media_type=doc.content_type or "application/pdf",
                headers={
                    "Content-Disposition": f'inline; filename="document-{doc.id}.pdf"',
                    "Cache-Control": "private, max-age=3600",
                },
            )

    @router.patch("/documents/{document_id}")
    def update_library_document(
        document_id: int, body: DocumentPatch, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """File a paper into a project and optional folder."""
        with db_session() as session:
            doc = _owned_document(session, document_id, ctx)
            if body.project_id is not None:
                project = session.get(Project, body.project_id)
                if project is None or project.org_id != ctx.org_id:
                    raise HTTPException(404, "project not found")
            doc.project_id = body.project_id
            doc.folder = (body.folder or "").strip() or None
            session.flush()
            return {"id": doc.id, "project_id": doc.project_id, "folder": doc.folder}

    @router.patch("/documents/{document_id}/metadata")
    def update_library_document_metadata(
        document_id: int,
        body: LibraryPaperMetadataPatch,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Edit one org-private deduplicated paper snapshot without lost updates."""
        requested_fields = set(body.metadata.model_fields_set)
        if not requested_fields:
            raise HTTPException(422, "choose at least one metadata field")
        raw_values = body.metadata.model_dump()
        if "year" in requested_fields:
            year = raw_values["year"]
            published_at = raw_values["published_at"]
            if (
                "published_at" in requested_fields
                and year is not None
                and published_at
                and (str(published_at)[:4] != str(year))
            ):
                raise HTTPException(422, "year must match published_at")
            if "published_at" not in requested_fields:
                raw_values["published_at"] = str(year) if year is not None else None
                requested_fields.add("published_at")
            requested_fields.remove("year")
        normalized: dict[str, Any] = {}
        text_limits = {
            "title": 500,
            "abstract": 20000,
            "published_at": 40,
            "container_title": 500,
            "volume": 100,
            "issue": 100,
            "pages": 100,
            "publisher": 300,
            "language": 80,
            "license": 200,
            "isbn": 100,
            "issn": 100,
            "item_type": 80,
            "subtitle": 500,
            "short_title": 500,
            "series_title": 500,
            "series_number": 100,
            "edition": 100,
            "publisher_place": 300,
            "accessed_at": 40,
            "archive": 300,
            "archive_location": 500,
            "citation_key": 200,
            "format": 200,
            "call_number": 200,
            "pmid": 80,
            "pmcid": 80,
            "extra": 2000,
            "selected_excerpt": 4000,
        }
        for field in requested_fields:
            value = raw_values[field]
            if field in text_limits:
                normalized[field] = (
                    _capture_text(str(value), text_limits[field]) if value is not None else None
                )
            elif field == "authors":
                authors: list[str] = []
                for raw_author in value or []:
                    author = _capture_text(raw_author, 300)
                    authors, _ = _merge_capture_authors(authors, [author] if author else [])
                normalized[field] = authors if value is not None else None
            elif field == "keywords":
                keywords: list[str] = []
                seen_keywords: set[str] = set()
                for raw_keyword in value or []:
                    keyword = _capture_text(raw_keyword, 100)
                    if keyword and keyword.casefold() not in seen_keywords:
                        keywords.append(keyword)
                        seen_keywords.add(keyword.casefold())
                normalized[field] = keywords if value is not None else None
            elif field == "doi":
                cleaned_doi = _capture_doi_identity(str(value or ""))
                if value and (not cleaned_doi):
                    raise HTTPException(422, "doi is not valid")
                normalized[field] = cleaned_doi or None
            elif field == "arxiv_id":
                normalized[field] = _capture_arxiv_id(str(value or "")) or None
            elif field == "source_url":
                normalized[field] = _original_capture_url(str(value)) if value else None
            elif field == "canonical_url":
                normalized[field] = _capture_paper_identity_url(str(value)) if value else None
            elif field == "pdf_url":
                normalized[field] = _original_capture_url(str(value)) if value else None
        published_at = normalized.get("published_at", _LIBRARY_MISSING)
        if published_at not in {_LIBRARY_MISSING, None, ""}:
            published_text = str(published_at)
            if re.fullmatch("\\d{4}(?:-\\d{2}(?:-\\d{2})?)?", published_text) is None:
                raise HTTPException(422, "published_at must be YYYY, YYYY-MM or YYYY-MM-DD")
            try:
                if len(published_text) == 7:
                    datetime.fromisoformat(f"{published_text}-01")
                elif len(published_text) == 10:
                    datetime.fromisoformat(published_text)
            except ValueError as exc:
                raise HTTPException(422, "published_at is not a valid date") from exc
        with db_session() as session:
            requested_lock_keys = [_LIBRARY_PAPER_METADATA_LOCK]
            if normalized.get("doi"):
                requested_lock_keys.append(f"doi:{normalized['doi']}")
            if normalized.get("canonical_url"):
                requested_lock_keys.append(
                    f"canonical:{_capture_canonical_hash(str(normalized['canonical_url']))}"
                )
            _capture_transaction_lock(session, ctx.org_id, *requested_lock_keys)
            owned = _owned_document(session, document_id, ctx)
            document = session.scalar(
                select(DocumentRow)
                .where(DocumentRow.id == owned.id, DocumentRow.org_id == ctx.org_id)
                .with_for_update()
            )
            assert document is not None
            rows = list(
                session.scalars(
                    select(DocumentRow).where(
                        DocumentRow.org_id == ctx.org_id,
                        DocumentRow.library_suppressed.is_(False),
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
            if document.id not in {row.id for row in rows}:
                raise HTTPException(404, "Library paper not found")
            metadata_by_document = {
                row.document_id: row
                for row in session.scalars(
                    select(BrowserCapturedPaperMetadataRow).where(
                        BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                        BrowserCapturedPaperMetadataRow.document_id.in_([item.id for item in rows]),
                    )
                ).all()
            }
            works = {
                row.id: row
                for row in session.scalars(
                    select(WorkRow).where(WorkRow.id.in_([item.work_id for item in rows]))
                ).all()
            }
            winners, components = _library_document_components(rows, metadata_by_document, works)
            component = next(
                (
                    component_id
                    for component_id, members in components.items()
                    if any(member.id == document.id for member in members)
                ),
                None,
            )
            if component is None:
                raise HTTPException(404, "Library paper not found")
            winner = winners[component]
            members = components[component]
            current = _library_component_metadata(winner, members, metadata_by_document, works)
            if session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(
                    session,
                    ctx.org_id,
                    *_capture_metadata_identity_keys(
                        doi_identity=_capture_doi_identity(current["metadata"].get("doi")),
                        canonical_url=str(current["metadata"].get("canonical_url") or ""),
                        checksum=next(
                            (member.checksum for member in members if member.checksum),
                            None,
                        ),
                    ),
                )
                session.scalars(
                    select(DocumentRow)
                    .where(DocumentRow.id.in_(sorted(member.id for member in members)))
                    .order_by(DocumentRow.id)
                    .with_for_update()
                ).all()
                session.scalars(
                    select(BrowserCapturedPaperMetadataRow)
                    .where(
                        BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                        BrowserCapturedPaperMetadataRow.document_id.in_(
                            sorted(member.id for member in members)
                        ),
                    )
                    .order_by(BrowserCapturedPaperMetadataRow.id)
                    .with_for_update()
                ).all()
            if body.expected_revision != current["revision"]:
                raise HTTPException(
                    409,
                    detail={
                        "code": "library_metadata_revision_conflict",
                        "message": "This paper changed in another tab. Review the latest metadata before saving again.",
                        "expected_revision": body.expected_revision,
                        "current_revision": current["revision"],
                        "metadata": current["metadata"],
                        "metadata_provenance": current["field_provenance"],
                    },
                )
            member_ids = {member.id for member in members}
            requested_doi = normalized.get("doi")
            requested_canonical = normalized.get("canonical_url")
            for other in rows:
                if other.id in member_ids:
                    continue
                other_metadata = metadata_by_document.get(other.id)
                other_work = works.get(other.work_id)
                if requested_doi and requested_doi == _capture_doi_identity(
                    other_metadata.doi
                    if other_metadata is not None and other_metadata.doi
                    else other_work.doi
                    if other_work is not None
                    else None
                ):
                    raise HTTPException(
                        409,
                        detail={
                            "code": "library_metadata_identity_conflict",
                            "field": "doi",
                            "message": "That DOI already belongs to another Library paper.",
                        },
                    )
                if (
                    requested_canonical
                    and other_metadata is not None
                    and (
                        other_metadata.canonical_url_hash
                        == _capture_canonical_hash(str(requested_canonical))
                    )
                ):
                    raise HTTPException(
                        409,
                        detail={
                            "code": "library_metadata_identity_conflict",
                            "field": "canonical_url",
                            "message": "That canonical URL already belongs to another Library paper.",
                        },
                    )
            target = metadata_by_document.get(winner.id)
            if target is None:
                target = _capture_merge_metadata(session, winner)
                metadata_by_document[winner.id] = target
            if target.user_id is None:
                target.user_id = ctx.user_id
            provenance = dict(target.provenance or {})
            bibliographic = dict(provenance.get("bibliographic") or {})
            manual_fields = set(provenance.get("manual_fields") or [])
            field_provenance = dict(provenance.get("field_provenance") or {})
            changed_fields: list[str] = []
            effective_values = dict(current["metadata"])
            now = datetime.now(UTC).isoformat()
            for field in sorted(requested_fields):
                value = normalized.get(field)
                current_value = effective_values.get(field)
                if body.mode == "fill_missing":
                    if value in (None, "", []):
                        continue
                    if field == "authors":
                        value, changed = _merge_capture_authors(
                            list(current_value or []), list(value or [])
                        )
                        if not changed:
                            continue
                    elif field == "keywords":
                        existing_keywords = list(current_value or [])
                        seen = {str(item).casefold() for item in existing_keywords}
                        additions = [
                            item for item in list(value or []) if str(item).casefold() not in seen
                        ]
                        if not additions:
                            continue
                        value = [*existing_keywords, *additions]
                    elif current_value not in (None, "", []):
                        continue
                if field == "title":
                    target.title = str(value or "")
                elif field == "authors":
                    target.authors = list(value or [])
                elif field == "abstract":
                    target.description = str(value or "")
                elif field == "published_at":
                    target.published_at = str(value) if value else None
                elif field == "doi":
                    target.doi = str(value or "")
                    target.doi_identity = str(value) if value else None
                elif field == "source_url":
                    target.source_url = str(value or "")
                elif field == "canonical_url":
                    target.canonical_url = str(value) if value else f"library:document:{winner.id}"
                    target.canonical_url_hash = hashlib.sha256(
                        (
                            str(value) if value else f"manual-cleared:{ctx.org_id}:{winner.id}"
                        ).encode()
                    ).hexdigest()
                elif field == "selected_excerpt":
                    provenance["selected_excerpt"] = value
                else:
                    bibliographic[field] = value
                if body.mode == "edit":
                    manual_fields.add(field)
                field_provenance[field] = {
                    "source": "user" if body.mode == "edit" else "user_fill",
                    "updated_at": now,
                }
                changed_fields.append(field)
            if changed_fields:
                provenance["bibliographic"] = bibliographic
                provenance["manual_fields"] = sorted(manual_fields)
                provenance["field_provenance"] = field_provenance
                provenance["last_edited_at"] = now
                target.provenance = provenance
                try:
                    session.flush()
                except IntegrityError as exc:
                    raise HTTPException(
                        409,
                        detail={
                            "code": "library_metadata_identity_conflict",
                            "message": "Those identifiers already belong to another Library paper.",
                        },
                    ) from exc
            updated = _library_component_metadata(winner, members, metadata_by_document, works)
            return {
                "id": winner.id,
                "mode": body.mode,
                "changed_fields": changed_fields,
                "metadata": updated["metadata"],
                "metadata_revision": updated["revision"],
                "metadata_provenance": updated["field_provenance"],
            }

    @router.post("/documents/{document_id}/figures", status_code=201)
    def save_document_figure(
        document_id: int,
        body: DocumentFigureCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Save a user-selected PDF figure to Visual Lab with source provenance."""
        with db_session() as session:
            _owned_document(session, document_id, ctx)
        try:
            image = base64.b64decode(body.image_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "image_base64 is not valid base64") from exc
        if len(image) > 10000000:
            raise HTTPException(422, "figure crops are limited to 10 MB")
        try:
            decoded, image_format = decode_image(image)
            width, height = decoded.size
        except UnsafeImageError as exc:
            raise HTTPException(422, "the selected figure is not a valid image") from exc
        if image_format != "PNG" or width < 80 or height < 80 or (width > 8000) or (height > 8000):
            raise HTTPException(422, "figure crops must be PNG images between 80 and 8000 px")
        with db_session() as session:
            doc = _owned_document(session, document_id, ctx)
            if doc.run_id is not None:
                run = session.get(Run, doc.run_id)
                if run is not None and _companion_paper_run_owner(run) is not None:
                    raise HTTPException(
                        409,
                        "Private Companion paper chats cannot create shared figures",
                    )
            work = session.get(WorkRow, doc.work_id)
            title = work.title if work else body.source_label.strip() or "Source paper"
            source_url = doc.url or ((work.payload or {}).get("oa_url") if work else None) or ""
            source_doi = work.doi if work else None
            source = {
                "type": "paper_figure",
                "document_id": doc.id,
                "work_id": doc.work_id,
                "paper_title": title,
                "page": body.page,
                "caption": body.caption.strip(),
                "url": source_url,
                "doi": source_doi,
                "license": doc.license,
                "legal_basis": doc.legal_basis,
            }
            _require_storage(session, ctx, len(image))
            figure = FigureRow(
                org_id=ctx.org_id,
                project_id=doc.project_id,
                prompt=body.caption.strip() or f"Figure from {title}, page {body.page}",
                context_run_id=doc.run_id,
                status="ok",
                model="Source paper",
                config={
                    "kind": "source",
                    "resolution": "original",
                    "aspect_ratio": f"{width}:{height}",
                    "review_passes": 0,
                    "exact": True,
                    "source": source,
                },
                byte_size=len(image),
            )
            session.add(figure)
            session.flush()
            figure_id = figure.id
            payload = _figure_json(figure, session.get(Run, doc.run_id) if doc.run_id else None)
        _figure_path(figure_id).write_bytes(image)
        return payload

    @router.post("/documents/bulk-delete")
    def bulk_delete_library_documents(
        body: DocumentBulkDelete, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Atomically remove several selected papers from the workspace Library."""
        selected = len(set(body.document_ids))
        with db_session() as session:
            ledger_rows, removable = _delete_library_document_rows(session, body.document_ids, ctx)
        _remove_document_blobs(removable)
        return {
            "deleted": selected,
            "ledger_rows_deleted": ledger_rows,
            "blobs_removed": len(removable),
        }

    @router.delete("/documents/{document_id}", status_code=204)
    def delete_library_document(
        document_id: int, ctx: AuthContext = Depends(require_session)
    ) -> Response:
        """Remove one deduplicated PDF from the workspace library."""
        with db_session() as session:
            _, removable = _delete_library_document_rows(session, [document_id], ctx)
        _remove_document_blobs(removable)
        return Response(status_code=204)

    @router.get("/documents")
    def list_library_documents(
        q: str = Query(default="", max_length=200),
        entry_id: int | None = Query(default=None, ge=1),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=200),
        ctx: AuthContext = Depends(require_auth),
    ) -> list[dict[str, Any]]:
        """The workspace library: every stored full text (acquired or
        uploaded), newest first, deduplicated by file so a paper attached to
        several chats appears once. `q` filters by title or work id."""
        with db_session() as session:
            rows = session.scalars(
                select(DocumentRow)
                .where(
                    DocumentRow.org_id == ctx.org_id,
                    DocumentRow.library_suppressed.is_(False),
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
                .order_by(
                    DocumentRow.run_id.is_(None).desc(),
                    DocumentRow.storage_path.is_not(None).desc(),
                    DocumentRow.id,
                )
            ).all()
            row_metadata = {
                row.document_id: row
                for row in session.scalars(
                    select(BrowserCapturedPaperMetadataRow).where(
                        BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                        BrowserCapturedPaperMetadataRow.document_id.in_(
                            [document.id for document in rows]
                        ),
                    )
                ).all()
            }
            row_works = {
                work.id: work
                for work in session.scalars(
                    select(WorkRow).where(WorkRow.id.in_([document.work_id for document in rows]))
                ).all()
            }
            winner_by_component, members_by_component = _library_document_components(
                rows, row_metadata, row_works
            )
            unique = list(winner_by_component.values())
            if entry_id is not None:
                target_component = next(
                    (
                        component
                        for component, members in members_by_component.items()
                        if any(member.id == entry_id for member in members)
                    ),
                    None,
                )
                unique = (
                    [winner_by_component[target_component]] if target_component is not None else []
                )
            unique.sort(key=lambda document: document.id, reverse=True)
            works = row_works
            effective_metadata: dict[int, dict[str, Any]] = {}
            for component, winner in winner_by_component.items():
                effective_metadata[winner.id] = _library_component_metadata(
                    winner, members_by_component[component], row_metadata, row_works
                )
            if q.strip():
                needle = q.strip().lower()
                matching_run_ids = {
                    run.id
                    for run in session.scalars(select(Run).where(Run.org_id == ctx.org_id)).all()
                    if _run_visible_to_user(run, ctx.user_id)
                    if needle in (run.title or run.question or "").lower()
                }
                matching_project_ids = {
                    project.id
                    for project in session.scalars(
                        select(Project).where(Project.org_id == ctx.org_id)
                    ).all()
                    if needle in project.name.lower()
                }

                def _title(doc: DocumentRow) -> str:
                    effective = effective_metadata.get(doc.id)
                    if effective is not None:
                        return str(effective["metadata"]["title"] or "")
                    work = works.get(doc.work_id)
                    return (work.title if work else "") or ""

                unique = [
                    d
                    for d in unique
                    if needle in _title(d).lower()
                    or (
                        (effective := effective_metadata.get(d.id)) is not None
                        and (
                            needle in str(effective["search_text"])
                            or bool(effective["run_ids"] & matching_run_ids)
                            or bool(effective["project_ids"] & matching_project_ids)
                        )
                    )
                ]
            run_ids = [d.run_id for d in unique if d.run_id is not None]
            runs = {
                r.id: r
                for r in session.scalars(
                    select(Run).where(Run.id.in_(run_ids), Run.org_id == ctx.org_id)
                ).all()
            }
            projects = {
                project.id: project
                for project in session.scalars(
                    select(Project).where(Project.org_id == ctx.org_id)
                ).all()
            }
            entries: list[dict[str, Any]] = []
            for d in unique[offset : offset + limit]:
                effective = effective_metadata.get(d.id)
                metadata = dict(effective["metadata"]) if effective else {}
                run = runs.get(d.run_id) if d.run_id is not None else None
                entries.append(
                    {
                        "id": d.id,
                        "work_id": d.work_id,
                        "title": metadata.get("title"),
                        "year": metadata.get("year"),
                        "source": d.source,
                        "legal_basis": d.legal_basis,
                        "license": metadata.get("license"),
                        "content_type": d.content_type,
                        "byte_size": d.byte_size,
                        "text_status": d.text_status,
                        "has_file": bool(d.checksum and d.storage_path),
                        "url": metadata.get("source_url"),
                        "doi": metadata.get("doi"),
                        "authors": list(metadata.get("authors") or []),
                        "browser_capture": dict(effective["capture_provenance"])
                        if effective
                        else {},
                        "metadata": metadata,
                        "metadata_revision": effective["revision"] if effective else None,
                        "metadata_provenance": effective["field_provenance"] if effective else {},
                        "created_at": d.created_at.isoformat(),
                        "project_id": d.project_id,
                        "project_name": projects[d.project_id].name
                        if d.project_id in projects
                        else None,
                        "folder": d.folder,
                        "run": {
                            "public_id": run.public_id,
                            "label": (run.title or run.question)[:80],
                        }
                        if run
                        else None,
                    }
                )
            return entries

    return router

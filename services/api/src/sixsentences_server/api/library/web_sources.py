"""Library service: web sources routes (4 operations under /library)."""

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.library.helpers import (
    _LIBRARY_MISSING,
    LibraryPaperMetadataFields,
    LibraryWebSourceCreate,
    _canonical_capture_url,
    _capture_arxiv_id,
    _capture_bibliographic_metadata,
    _capture_canonical_hash,
    _capture_text,
    _original_capture_url,
)
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.documents import (
    _capture_doi_identity,
    _capture_transaction_lock,
    _library_web_source_json,
    _library_web_source_metadata,
    _merge_capture_authors,
)
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    BrowserCaptureReceiptRow,
    LibraryWebSourceRow,
    Project,
    db_session,
)


class LibraryWebSourceMetadataFields(LibraryPaperMetadataFields):
    """Editable capture fields for a saved web source."""

    site_name: str | None = Field(default=None, max_length=200)
    selected_excerpt: str | None = Field(default=None, max_length=4000)
    source_kind: Literal["paper", "web"] | None = None


class LibraryWebSourceMetadataPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(min_length=71, max_length=71, pattern="^sha256:[a-f0-9]{64}$")
    mode: Literal["fill_missing", "edit"]
    metadata: LibraryWebSourceMetadataFields


MAX_LIBRARY_WEB_SOURCES_PER_ORG = 10000


_LIBRARY_WEB_METADATA_LOCK = "0:library-web-metadata"


def _fill_library_web_source_metadata(
    row: LibraryWebSourceRow,
    *,
    title: str,
    site_name: str,
    authors: list[str],
    published_at: str | None,
    description: str,
    selected_excerpt: str,
    doi: str,
    bibliographic: Mapping[str, Any],
) -> list[str]:
    """Fill only absent web-source details; explicit user decisions always win."""
    provenance = dict(row.provenance or {})
    manual_fields = set(provenance.get("manual_fields") or [])
    changed: list[str] = []
    scalar_values: tuple[tuple[str, Any], ...] = (
        ("title", title),
        ("site_name", site_name),
        ("published_at", published_at),
        ("description", description),
        ("selected_excerpt", selected_excerpt),
        ("doi", doi),
    )
    for field, value in scalar_values:
        manual_field = "abstract" if field == "description" else field
        if manual_field not in manual_fields and (not getattr(row, field)) and value:
            setattr(row, field, value)
            changed.append(field)
    if "authors" not in manual_fields:
        merged_authors, authors_changed = _merge_capture_authors(list(row.authors or []), authors)
        if authors_changed:
            row.authors = merged_authors
            changed.append("authors")
    stored_bibliographic = dict(provenance.get("bibliographic") or {})
    for field, value in bibliographic.items():
        if (
            field not in manual_fields
            and field not in stored_bibliographic
            and (value not in (None, "", [], {}))
        ):
            stored_bibliographic[field] = value
            changed.append(f"bibliographic.{field}")
    if stored_bibliographic:
        provenance["bibliographic"] = stored_bibliographic
    if changed:
        row.provenance = provenance
    return changed


def save_library_web_source(
    body: LibraryWebSourceCreate,
    response: Response,
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    original_url = _original_capture_url(body.url)
    requested_canonical = _canonical_capture_url(body.canonical_url or body.url)
    canonical_warning = ""
    original_canonical = _canonical_capture_url(body.url)
    if urlsplit(requested_canonical).hostname != urlsplit(original_canonical).hostname:
        canonical_url = original_canonical
        canonical_warning = "Cross-host canonical URL was ignored."
    else:
        canonical_url = requested_canonical
    url_hash = hashlib.sha256(canonical_url.encode()).hexdigest()
    authors = [_capture_text(author, 200) for author in body.authors if _capture_text(author, 200)][
        :50
    ]
    bibliographic_metadata = _capture_bibliographic_metadata(body.metadata)
    payload = {
        "canonical_url": canonical_url,
        "original_url": original_url,
        "title": _capture_text(body.title, 500),
        "site_name": _capture_text(body.site_name, 200),
        "authors": authors,
        "published_at": body.published_at,
        "description": _capture_text(body.description, 2000),
        "selected_excerpt": _capture_text(body.selected_excerpt, 4000),
        "source_kind": body.source_kind,
        "doi": _capture_text(body.doi, 300),
        "project_id": body.project_id,
        **({"metadata": bibliographic_metadata} if bibliographic_metadata else {}),
    }
    payload_sha256 = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    with db_session() as session:
        _capture_transaction_lock(
            session,
            ctx.org_id,
            _LIBRARY_WEB_METADATA_LOCK,
            f"capture:{body.capture_id}",
            f"web:{canonical_url}",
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
            if receipt.payload_sha256 != payload_sha256:
                raise HTTPException(409, "capture_id was already used for different content")
            captured = (
                session.get(LibraryWebSourceRow, receipt.web_source_id)
                if receipt.web_source_id is not None
                else None
            )
            if captured is None or captured.org_id != ctx.org_id:
                raise HTTPException(409, "the original captured source no longer exists")
            response.status_code = 200
            return {
                "capture_id": body.capture_id,
                "status": "duplicate",
                "item": _library_web_source_json(captured),
                "warnings": [canonical_warning] if canonical_warning else [],
            }
        replay = session.scalar(
            select(LibraryWebSourceRow).where(
                LibraryWebSourceRow.org_id == ctx.org_id,
                LibraryWebSourceRow.capture_id == body.capture_id,
            )
        )
        if replay is not None:
            if replay.payload_sha256 != payload_sha256:
                raise HTTPException(409, "capture_id was already used for different content")
            session.add(
                BrowserCaptureReceiptRow(
                    org_id=ctx.org_id,
                    user_id=ctx.user_id,
                    capture_id=body.capture_id,
                    payload_sha256=payload_sha256,
                    web_source_id=replay.id,
                )
            )
            response.status_code = 200
            return {
                "capture_id": body.capture_id,
                "status": "duplicate",
                "item": _library_web_source_json(replay),
                "warnings": [canonical_warning] if canonical_warning else [],
            }
        existing = session.scalar(
            select(LibraryWebSourceRow).where(
                LibraryWebSourceRow.org_id == ctx.org_id,
                LibraryWebSourceRow.canonical_url_hash == url_hash,
            )
        )
        if existing is not None:
            metadata_fields_added = _fill_library_web_source_metadata(
                existing,
                title=str(payload["title"]),
                site_name=str(payload["site_name"]),
                authors=authors,
                published_at=body.published_at,
                description=str(payload["description"]),
                selected_excerpt=str(payload["selected_excerpt"]),
                doi=str(payload["doi"]),
                bibliographic=bibliographic_metadata,
            )
            receipt = BrowserCaptureReceiptRow(
                org_id=ctx.org_id,
                user_id=ctx.user_id,
                capture_id=body.capture_id,
                payload_sha256=payload_sha256,
                web_source_id=existing.id,
            )
            session.add(receipt)
            try:
                session.flush()
            except IntegrityError as exc:
                session.rollback()
                bound = session.scalar(
                    select(BrowserCaptureReceiptRow).where(
                        BrowserCaptureReceiptRow.org_id == ctx.org_id,
                        BrowserCaptureReceiptRow.capture_id == body.capture_id,
                    )
                )
                if bound is None or bound.payload_sha256 != payload_sha256:
                    raise HTTPException(
                        409, "capture_id was already used for different content"
                    ) from exc
            response.status_code = 200
            return {
                "capture_id": body.capture_id,
                "status": "metadata_enriched" if metadata_fields_added else "duplicate",
                "metadata_fields_added": metadata_fields_added,
                "item": _library_web_source_json(existing),
                "warnings": [canonical_warning] if canonical_warning else [],
            }
        source_count = int(
            session.scalar(
                select(func.count(LibraryWebSourceRow.id)).where(
                    LibraryWebSourceRow.org_id == ctx.org_id
                )
            )
            or 0
        )
        if source_count >= MAX_LIBRARY_WEB_SOURCES_PER_ORG:
            raise HTTPException(409, "This workspace reached its Browser Capture web-source limit.")
        row = LibraryWebSourceRow(
            org_id=ctx.org_id,
            created_by=ctx.user_id,
            project_id=body.project_id,
            canonical_url=canonical_url,
            canonical_url_hash=url_hash,
            capture_id=body.capture_id,
            payload_sha256=payload_sha256,
            original_url=original_url,
            title=str(payload["title"]),
            site_name=str(payload["site_name"]),
            authors=authors,
            published_at=body.published_at,
            description=str(payload["description"]),
            selected_excerpt=str(payload["selected_excerpt"]),
            source_kind=body.source_kind,
            doi=str(payload["doi"]),
            provenance={
                "captured_at": body.captured_at.isoformat(),
                "source_url": original_url,
                "canonicalization_version": 1,
                "metadata_fields": sorted(set(body.metadata_fields)),
                "extension_version": body.extension_version,
                "capture_id": body.capture_id,
                "bibliographic": bibliographic_metadata,
            },
        )
        session.add(row)
        try:
            session.flush()
            session.add(
                BrowserCaptureReceiptRow(
                    org_id=ctx.org_id,
                    user_id=ctx.user_id,
                    capture_id=body.capture_id,
                    payload_sha256=payload_sha256,
                    web_source_id=row.id,
                )
            )
            session.flush()
        except IntegrityError as exc:
            session.rollback()
            replay = session.scalar(
                select(LibraryWebSourceRow).where(
                    LibraryWebSourceRow.org_id == ctx.org_id,
                    LibraryWebSourceRow.capture_id == body.capture_id,
                )
            )
            if replay is not None:
                if replay.payload_sha256 != payload_sha256:
                    raise HTTPException(
                        409, "capture_id was already used for different content"
                    ) from exc
                response.status_code = 200
                return {
                    "capture_id": body.capture_id,
                    "status": "duplicate",
                    "item": _library_web_source_json(replay),
                    "warnings": [canonical_warning] if canonical_warning else [],
                }
            existing = session.scalar(
                select(LibraryWebSourceRow).where(
                    LibraryWebSourceRow.org_id == ctx.org_id,
                    LibraryWebSourceRow.canonical_url_hash == url_hash,
                )
            )
            if existing is None:
                raise
            response.status_code = 200
            return {
                "capture_id": body.capture_id,
                "status": "duplicate",
                "item": _library_web_source_json(existing),
                "warnings": [canonical_warning] if canonical_warning else [],
            }
        return {
            "capture_id": body.capture_id,
            "status": "created",
            "item": _library_web_source_json(row),
            "warnings": [canonical_warning] if canonical_warning else [],
        }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the web sources routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/library/web-sources")
    def list_library_web_sources(
        q: str = Query(default="", max_length=200),
        entry_id: str = Query(default="", max_length=128),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=200),
        ctx: AuthContext = Depends(require_auth),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            statement = select(LibraryWebSourceRow).where(LibraryWebSourceRow.org_id == ctx.org_id)
            if entry_id:
                statement = statement.where(LibraryWebSourceRow.public_id == entry_id)
            needle = q.strip().lower()
            if needle:
                like = f"%{needle}%"
                statement = statement.where(
                    or_(
                        func.lower(LibraryWebSourceRow.title).like(like),
                        func.lower(LibraryWebSourceRow.site_name).like(like),
                        func.lower(LibraryWebSourceRow.canonical_url).like(like),
                        func.lower(LibraryWebSourceRow.original_url).like(like),
                        func.lower(LibraryWebSourceRow.doi).like(like),
                        func.lower(LibraryWebSourceRow.description).like(like),
                        func.lower(LibraryWebSourceRow.selected_excerpt).like(like),
                    )
                )
            rows = session.scalars(
                statement.order_by(LibraryWebSourceRow.id.desc()).offset(offset).limit(limit)
            ).all()
            return [_library_web_source_json(row) for row in rows]

    router.post("/library/web-sources", status_code=201)(save_library_web_source)

    @router.patch("/library/web-sources/{source_id}")
    def update_library_web_source_metadata(
        source_id: str,
        body: LibraryWebSourceMetadataPatch,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Edit an org-scoped web-source snapshot with optimistic concurrency."""
        requested_fields = set(body.metadata.model_fields_set)
        if not requested_fields:
            raise HTTPException(422, "choose at least one metadata field")
        values = body.metadata.model_dump()
        if "year" in requested_fields:
            year = values["year"]
            published_at = values["published_at"]
            if (
                "published_at" in requested_fields
                and year is not None
                and published_at
                and (str(published_at)[:4] != str(year))
            ):
                raise HTTPException(422, "year must match published_at")
            if "published_at" not in requested_fields:
                values["published_at"] = str(year) if year is not None else None
                requested_fields.add("published_at")
            requested_fields.remove("year")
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
            "site_name": 200,
            "selected_excerpt": 4000,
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
        }
        normalized: dict[str, Any] = {}
        for field in requested_fields:
            value = values[field]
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
                doi = _capture_doi_identity(str(value or ""))
                if value and (not doi):
                    raise HTTPException(422, "doi is not valid")
                normalized[field] = doi or None
            elif field == "arxiv_id":
                normalized[field] = _capture_arxiv_id(str(value or "")) or None
            elif field in {"source_url", "pdf_url"}:
                normalized[field] = _original_capture_url(str(value)) if value else None
            elif field == "canonical_url":
                normalized[field] = _canonical_capture_url(str(value)) if value else None
            elif field == "source_kind":
                normalized[field] = value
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
            requested_lock_keys = [_LIBRARY_WEB_METADATA_LOCK]
            if normalized.get("canonical_url"):
                requested_lock_keys.append(f"web:{normalized['canonical_url']}")
            _capture_transaction_lock(session, ctx.org_id, *requested_lock_keys)
            row = session.scalar(
                select(LibraryWebSourceRow)
                .where(
                    LibraryWebSourceRow.public_id == source_id,
                    LibraryWebSourceRow.org_id == ctx.org_id,
                )
                .with_for_update()
            )
            if row is None:
                raise HTTPException(404, "web source not found")
            if session.get_bind().dialect.name == "postgresql":
                _capture_transaction_lock(
                    session,
                    ctx.org_id,
                    _LIBRARY_WEB_METADATA_LOCK,
                    f"web:{row.canonical_url}",
                )
            current = _library_web_source_metadata(row)
            if body.expected_revision != current["revision"]:
                raise HTTPException(
                    409,
                    detail={
                        "code": "library_metadata_revision_conflict",
                        "message": "This source changed in another tab. Review the latest metadata before saving again.",
                        "expected_revision": body.expected_revision,
                        "current_revision": current["revision"],
                        "metadata": current["metadata"],
                        "metadata_provenance": current["field_provenance"],
                    },
                )
            canonical = normalized.get("canonical_url")
            if canonical:
                collision = session.scalar(
                    select(LibraryWebSourceRow.id).where(
                        LibraryWebSourceRow.org_id == ctx.org_id,
                        LibraryWebSourceRow.id != row.id,
                        LibraryWebSourceRow.canonical_url_hash
                        == _capture_canonical_hash(str(canonical)),
                    )
                )
                if collision is not None:
                    raise HTTPException(
                        409,
                        detail={
                            "code": "library_metadata_identity_conflict",
                            "field": "canonical_url",
                            "message": "That canonical URL already belongs to another source.",
                        },
                    )
            provenance = dict(row.provenance or {})
            bibliographic = dict(provenance.get("bibliographic") or {})
            manual_fields = set(provenance.get("manual_fields") or [])
            field_provenance = dict(provenance.get("field_provenance") or {})
            effective_values = dict(current["metadata"])
            changed_fields: list[str] = []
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
                    row.title = str(value or "")
                elif field == "authors":
                    row.authors = list(value or [])
                elif field == "abstract":
                    row.description = str(value or "")
                elif field == "published_at":
                    row.published_at = str(value) if value else None
                elif field == "doi":
                    row.doi = str(value or "")
                elif field == "source_url":
                    row.original_url = str(value or "")
                elif field == "canonical_url":
                    row.canonical_url = (
                        str(value) if value else f"library:web-source:{row.public_id}"
                    )
                    row.canonical_url_hash = hashlib.sha256(
                        (
                            str(value) if value else f"manual-cleared:{ctx.org_id}:web:{row.id}"
                        ).encode()
                    ).hexdigest()
                elif field == "site_name":
                    row.site_name = str(value or "")
                elif field == "selected_excerpt":
                    row.selected_excerpt = str(value or "")
                elif field == "source_kind":
                    row.source_kind = str(value or "web")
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
                row.provenance = provenance
                try:
                    session.flush()
                except IntegrityError as exc:
                    raise HTTPException(
                        409,
                        detail={
                            "code": "library_metadata_identity_conflict",
                            "message": "Those identifiers already belong to another web source.",
                        },
                    ) from exc
            result = _library_web_source_json(row)
            return {**result, "mode": body.mode, "changed_fields": changed_fields}

    @router.delete("/library/web-sources/{source_id}", status_code=204)
    def delete_library_web_source(
        source_id: str, ctx: AuthContext = Depends(require_session)
    ) -> Response:
        with db_session() as session:
            row = session.scalar(
                select(LibraryWebSourceRow).where(
                    LibraryWebSourceRow.public_id == source_id,
                    LibraryWebSourceRow.org_id == ctx.org_id,
                )
            )
            if row is None:
                raise HTTPException(404, "web source not found")
            session.execute(
                delete(BrowserCaptureReceiptRow).where(
                    BrowserCaptureReceiptRow.web_source_id == row.id
                )
            )
            session.delete(row)
        return Response(status_code=204)

    return router

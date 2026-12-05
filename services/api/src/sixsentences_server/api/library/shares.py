"""Library service: shares routes (10 operations under /library)."""

import json
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.store import LocalDocumentStore
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.library.helpers import (
    _browser_capture_web_url,
    _library_component_metadata,
    _library_document_components,
)
from sixsentences_server.api.shared.auth import require_owner, require_session
from sixsentences_server.api.shared.documents import (
    _capture_transaction_lock,
    _library_web_source_metadata,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    BrowserCapturedPaperMetadataRow,
    DocumentRow,
    LibraryAccessGrantRow,
    LibraryWebSourceRow,
    Org,
    Project,
    Run,
    User,
    WorkRow,
    db_session,
)
from sixsentences_server.core.db import companion_paper_run_owner as _companion_paper_run_owner
from sixsentences_server.reporting.library_citations import (
    CITATION_FORMATS,
    record_from_metadata,
    render_citation,
)


class LibraryShareCreate(BaseModel):
    """Create an account-bound viewer grant after an explicit rights check."""

    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=320)
    scope: Literal["library", "project"]
    project_id: int | None = Field(default=None, ge=1)
    role: Literal["viewer"] = "viewer"
    rights_confirmed: Literal[True]

    @model_validator(mode="after")
    def validate_scope(self) -> "LibraryShareCreate":
        if self.scope == "library" and self.project_id is not None:
            raise ValueError("project_id must be omitted for a whole-Library share")
        if self.scope == "project" and self.project_id is None:
            raise ValueError("project_id is required for a project share")
        return self


_LIBRARY_SHARE_RIGHTS_STATEMENT_VERSION = "library-share-v1"


_LIBRARY_SHARE_WRITE_LOCK = threading.RLock()


def _library_share_scope(
    row: LibraryAccessGrantRow,
) -> Literal["library", "project"]:
    return "project" if row.project_id is not None else "library"


def _library_share_timestamp(value: datetime) -> str:
    """Serialize SQLite-naive and PostgreSQL-aware grant times identically."""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


def _library_share_project(session: Session, row: LibraryAccessGrantRow) -> Project | None:
    if row.project_id is None:
        return None
    project = session.get(Project, row.project_id)
    if project is None or project.org_id != row.org_id:
        return None
    return project


def _library_share_owner(session: Session, row: LibraryAccessGrantRow) -> tuple[Org, User | None]:
    org = session.get(Org, row.org_id)
    if org is None:
        raise HTTPException(404, "Library share not found")
    owner = (
        session.get(User, row.created_by_user_id) if row.created_by_user_id is not None else None
    )
    if owner is None or owner.org_id != row.org_id:
        owner = session.scalar(
            select(User)
            .where(
                User.org_id == row.org_id,
                User.role == "owner",
                User.is_active.is_(True),
            )
            .order_by(User.id)
        )
    return (org, owner)


def _outgoing_library_share_json(session: Session, row: LibraryAccessGrantRow) -> dict[str, Any]:
    grantee = session.get(User, row.grantee_user_id)
    if grantee is None:
        raise HTTPException(404, "Library share recipient not found")
    project = _library_share_project(session, row)
    return {
        "id": row.public_id,
        "scope": _library_share_scope(row),
        "project_id": row.project_id,
        "project_name": project.name if project is not None else None,
        "role": "viewer",
        "grantee": {"email": grantee.email, "first_name": grantee.first_name},
        "rights_statement_version": row.rights_statement_version,
        "rights_confirmed_at": _library_share_timestamp(row.rights_confirmed_at),
        "created_at": _library_share_timestamp(row.created_at),
    }


def _received_library_share_json(session: Session, row: LibraryAccessGrantRow) -> dict[str, Any]:
    org, owner = _library_share_owner(session, row)
    project = _library_share_project(session, row)
    return {
        "id": row.public_id,
        "scope": _library_share_scope(row),
        "project_id": row.project_id,
        "project_name": project.name if project is not None else None,
        "role": "viewer",
        "owner": {
            "name": org.name,
            "email": owner.email if owner is not None else "",
        },
        "rights_statement_version": row.rights_statement_version,
        "created_at": _library_share_timestamp(row.created_at),
    }


def _received_library_share(
    session: Session, share_id: str, ctx: AuthContext
) -> LibraryAccessGrantRow:
    row = session.scalar(
        select(LibraryAccessGrantRow).where(
            LibraryAccessGrantRow.public_id == share_id,
            LibraryAccessGrantRow.grantee_user_id == ctx.user_id,
            LibraryAccessGrantRow.role == "viewer",
            LibraryAccessGrantRow.revoked_at.is_(None),
        )
    )
    if row is None:
        raise HTTPException(404, "Library share not found")
    if session.get(Org, row.org_id) is None:
        raise HTTPException(404, "Library share not found")
    if row.project_id is not None and _library_share_project(session, row) is None:
        raise HTTPException(404, "Library share not found")
    return row


def _shared_library_document_rows(
    session: Session, grant: LibraryAccessGrantRow
) -> list[DocumentRow]:
    statement = select(DocumentRow).where(
        DocumentRow.org_id == grant.org_id,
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
    if grant.project_id is not None:
        statement = statement.where(DocumentRow.project_id == grant.project_id)
    rows = list(
        session.scalars(
            statement.order_by(DocumentRow.storage_path.is_not(None).desc(), DocumentRow.id)
        ).all()
    )
    run_ids = {row.run_id for row in rows if row.run_id is not None}
    runs_by_id = {
        run.id: run
        for run in session.scalars(
            select(Run).where(Run.org_id == grant.org_id, Run.id.in_(run_ids))
        ).all()
    }
    return [
        row
        for row in rows
        if row.run_id is None
        or (
            (run := runs_by_id.get(row.run_id)) is not None
            and _companion_paper_run_owner(run) is None
        )
    ]


def _shared_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _browser_capture_web_url(value)
    except HTTPException:
        return None


def _shared_library_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    safe = dict(metadata)
    for field in ("source_url", "canonical_url", "pdf_url"):
        safe[field] = _shared_url(safe.get(field))
    return safe


def _shared_document_state(
    session: Session, grant: LibraryAccessGrantRow
) -> tuple[
    dict[int, DocumentRow],
    dict[int, list[DocumentRow]],
    dict[int, BrowserCapturedPaperMetadataRow],
    dict[str, WorkRow],
]:
    rows = _shared_library_document_rows(session, grant)
    metadata_by_document = {
        row.document_id: row
        for row in session.scalars(
            select(BrowserCapturedPaperMetadataRow).where(
                BrowserCapturedPaperMetadataRow.org_id == grant.org_id,
                BrowserCapturedPaperMetadataRow.document_id.in_([document.id for document in rows]),
            )
        ).all()
    }
    works = {
        row.id: row
        for row in session.scalars(
            select(WorkRow).where(WorkRow.id.in_([document.work_id for document in rows]))
        ).all()
    }
    winners, components = _library_document_components(rows, metadata_by_document, works)
    return (winners, components, metadata_by_document, works)


def _shared_document_json(
    session: Session,
    grant: LibraryAccessGrantRow,
    document: DocumentRow,
    members: list[DocumentRow],
    metadata_by_document: Mapping[int, BrowserCapturedPaperMetadataRow],
    works: Mapping[str, WorkRow],
) -> dict[str, Any]:
    effective = _library_component_metadata(document, members, metadata_by_document, works)
    metadata = _shared_library_metadata(effective["metadata"])
    project = session.get(Project, document.project_id) if document.project_id else None
    org, _owner = _library_share_owner(session, grant)
    return {
        "id": document.id,
        "work_id": document.work_id,
        "title": metadata.get("title"),
        "year": metadata.get("year"),
        "source": document.source,
        "legal_basis": document.legal_basis,
        "license": metadata.get("license"),
        "content_type": document.content_type,
        "byte_size": document.byte_size,
        "text_status": document.text_status,
        "has_file": bool(document.checksum and document.storage_path),
        "url": metadata.get("source_url"),
        "doi": metadata.get("doi"),
        "authors": list(metadata.get("authors") or []),
        "metadata": metadata,
        "metadata_revision": effective["revision"],
        "created_at": document.created_at.isoformat(),
        "project_id": document.project_id,
        "project_name": project.name
        if project is not None and project.org_id == grant.org_id
        else None,
        "folder": document.folder,
        "access_role": "viewer",
        "share_id": grant.public_id,
        "library_owner": {"name": org.name},
    }


def _shared_document_component(
    session: Session, grant: LibraryAccessGrantRow, document_id: int
) -> tuple[
    DocumentRow,
    list[DocumentRow],
    dict[int, BrowserCapturedPaperMetadataRow],
    dict[str, WorkRow],
]:
    winners, components, metadata_by_document, works = _shared_document_state(session, grant)
    for component_id, members in components.items():
        if any(member.id == document_id for member in members):
            return (winners[component_id], members, metadata_by_document, works)
    raise HTTPException(404, "shared Library paper not found")


def _shared_web_source_json(
    session: Session, grant: LibraryAccessGrantRow, row: LibraryWebSourceRow
) -> dict[str, Any]:
    snapshot = _library_web_source_metadata(row)
    metadata = _shared_library_metadata(snapshot["metadata"])
    project = session.get(Project, row.project_id) if row.project_id else None
    org, _owner = _library_share_owner(session, grant)
    return {
        "id": row.public_id,
        "title": row.title,
        "url": _shared_url(row.original_url),
        "canonical_url": _shared_url(row.canonical_url),
        "site_name": row.site_name,
        "authors": list(row.authors or []),
        "published_at": row.published_at,
        "description": row.description,
        "selected_excerpt": row.selected_excerpt,
        "source_kind": row.source_kind,
        "doi": row.doi,
        "project_id": row.project_id,
        "project_name": project.name
        if project is not None and project.org_id == grant.org_id
        else None,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "metadata": metadata,
        "access_role": "viewer",
        "share_id": grant.public_id,
        "library_owner": {"name": org.name},
    }


def _shared_web_source(
    session: Session, grant: LibraryAccessGrantRow, source_id: str
) -> LibraryWebSourceRow:
    statement = select(LibraryWebSourceRow).where(
        LibraryWebSourceRow.public_id == source_id,
        LibraryWebSourceRow.org_id == grant.org_id,
    )
    if grant.project_id is not None:
        statement = statement.where(LibraryWebSourceRow.project_id == grant.project_id)
    row = session.scalar(statement)
    if row is None:
        raise HTTPException(404, "shared Library web source not found")
    return row


def build_router(ctx: AppContext) -> APIRouter:
    """Register the shares routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/library/shares")
    def list_outgoing_library_shares(
        response: Response, ctx: AuthContext = Depends(require_owner)
    ) -> list[dict[str, Any]]:
        """List active Library grants created by this workspace owner."""
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            rows = session.scalars(
                select(LibraryAccessGrantRow)
                .where(
                    LibraryAccessGrantRow.org_id == ctx.org_id,
                    LibraryAccessGrantRow.revoked_at.is_(None),
                )
                .order_by(LibraryAccessGrantRow.created_at.desc())
            ).all()
            return [_outgoing_library_share_json(session, row) for row in rows]

    @router.post("/library/shares", status_code=201)
    def create_library_share(
        body: LibraryShareCreate,
        response: Response,
        ctx: AuthContext = Depends(require_owner),
    ) -> dict[str, Any]:
        """Grant one existing account read-only Library access.

        The scope is dynamic: it includes current and future stored PDFs and
        saved web sources in the whole Library or selected project. The owner
        must explicitly confirm that they are authorized to share that
        material. No run, private annotation or capture provenance is shared.
        """
        normalized_email = body.email.strip().lower()
        response.headers["Cache-Control"] = "private, no-store"
        with _LIBRARY_SHARE_WRITE_LOCK, db_session() as session:
            grantee = session.scalar(
                select(User).where(
                    User.email == normalized_email,
                    User.is_active.is_(True),
                    User.email_verified_at.is_not(None),
                )
            )
            if grantee is None:
                raise HTTPException(
                    404,
                    "No active, verified SixSentences account can receive this share.",
                )
            if grantee.id == ctx.user_id or grantee.org_id == ctx.org_id:
                raise HTTPException(
                    409, "That account already has access to this workspace Library."
                )
            _capture_transaction_lock(session, ctx.org_id, f"library-share-recipient:{grantee.id}")
            _capture_transaction_lock(session, ctx.org_id, "library-share-count")
            project: Project | None = None
            if body.project_id is not None:
                project = session.get(Project, body.project_id)
                if project is None or project.org_id != ctx.org_id:
                    raise HTTPException(404, "project not found")
            active = list(
                session.scalars(
                    select(LibraryAccessGrantRow)
                    .where(
                        LibraryAccessGrantRow.org_id == ctx.org_id,
                        LibraryAccessGrantRow.grantee_user_id == grantee.id,
                        LibraryAccessGrantRow.revoked_at.is_(None),
                    )
                    .order_by(LibraryAccessGrantRow.id)
                ).all()
            )
            exact = next((row for row in active if row.project_id == body.project_id), None)
            if exact is not None:
                response.status_code = 200
                return _outgoing_library_share_json(session, exact)
            if body.project_id is None and active:
                raise HTTPException(
                    409,
                    detail={
                        "code": "library_share_scope_overlap",
                        "message": "Revoke the recipient's project shares before sharing the whole Library.",
                    },
                )
            if body.project_id is not None and any(row.project_id is None for row in active):
                raise HTTPException(
                    409,
                    detail={
                        "code": "library_share_scope_overlap",
                        "message": "This recipient already has access to the whole Library.",
                    },
                )
            active_share_count = (
                session.scalar(
                    select(func.count())
                    .select_from(LibraryAccessGrantRow)
                    .where(
                        LibraryAccessGrantRow.org_id == ctx.org_id,
                        LibraryAccessGrantRow.revoked_at.is_(None),
                    )
                )
                or 0
            )
            if active_share_count >= 100:
                raise HTTPException(
                    409,
                    detail={
                        "code": "library_share_limit_reached",
                        "message": "This workspace already has 100 active Library shares. Revoke an unused share before adding another.",
                    },
                )
            now = datetime.now(UTC)
            row = LibraryAccessGrantRow(
                org_id=ctx.org_id,
                grantee_user_id=grantee.id,
                project_id=project.id if project is not None else None,
                role="viewer",
                created_by_user_id=ctx.user_id,
                rights_statement_version=_LIBRARY_SHARE_RIGHTS_STATEMENT_VERSION,
                rights_confirmed_at=now,
                created_at=now,
            )
            try:
                with session.begin_nested():
                    session.add(row)
                    session.flush()
            except IntegrityError:
                replay = session.scalar(
                    select(LibraryAccessGrantRow).where(
                        LibraryAccessGrantRow.org_id == ctx.org_id,
                        LibraryAccessGrantRow.grantee_user_id == grantee.id,
                        LibraryAccessGrantRow.project_id == body.project_id
                        if body.project_id is not None
                        else LibraryAccessGrantRow.project_id.is_(None),
                        LibraryAccessGrantRow.revoked_at.is_(None),
                    )
                )
                if replay is None:
                    raise HTTPException(
                        409,
                        "Library access changed concurrently. Review the active shares.",
                    ) from None
                response.status_code = 200
                return _outgoing_library_share_json(session, replay)
            return _outgoing_library_share_json(session, row)

    @router.delete("/library/shares/{share_id}", status_code=204)
    def revoke_library_share(share_id: str, ctx: AuthContext = Depends(require_owner)) -> Response:
        """Revoke one exact grant while retaining its non-secret audit row."""
        with _LIBRARY_SHARE_WRITE_LOCK, db_session() as session:
            row = session.scalar(
                select(LibraryAccessGrantRow).where(
                    LibraryAccessGrantRow.public_id == share_id,
                    LibraryAccessGrantRow.org_id == ctx.org_id,
                    LibraryAccessGrantRow.revoked_at.is_(None),
                )
            )
            if row is None:
                raise HTTPException(404, "Library share not found")
            _capture_transaction_lock(
                session, ctx.org_id, f"library-share-recipient:{row.grantee_user_id}"
            )
            row.revoked_at = datetime.now(UTC)
            row.revoked_by_user_id = ctx.user_id
            session.flush()
        return Response(status_code=204)

    @router.get("/library/shares/received")
    def list_received_library_shares(
        response: Response, ctx: AuthContext = Depends(require_session)
    ) -> list[dict[str, Any]]:
        """List active read-only Library grants addressed to this account."""
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            rows = session.scalars(
                select(LibraryAccessGrantRow)
                .where(
                    LibraryAccessGrantRow.grantee_user_id == ctx.user_id,
                    LibraryAccessGrantRow.revoked_at.is_(None),
                )
                .order_by(LibraryAccessGrantRow.created_at.desc())
            ).all()
            return [
                _received_library_share_json(session, row)
                for row in rows
                if row.project_id is None or _library_share_project(session, row) is not None
            ]

    @router.get("/library/shares/received/{share_id}/documents")
    def list_shared_library_documents(
        share_id: str,
        response: Response,
        q: str = Query(default="", max_length=200),
        entry_id: int | None = Query(default=None, ge=1),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=200),
        ctx: AuthContext = Depends(require_session),
    ) -> list[dict[str, Any]]:
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            grant = _received_library_share(session, share_id, ctx)
            winners_by_component, components, metadata_by_document, works = _shared_document_state(
                session, grant
            )
            winners = list(winners_by_component.values())
            winner_components = {
                winner.id: component_id for component_id, winner in winners_by_component.items()
            }
            if entry_id is not None:
                winners = [
                    winner
                    for winner in winners
                    if any(
                        member.id == entry_id for member in components[winner_components[winner.id]]
                    )
                ]
            needle = q.strip().casefold()
            if needle:
                winners = [
                    winner
                    for winner in winners
                    if needle
                    in json.dumps(
                        _shared_library_metadata(
                            _library_component_metadata(
                                winner,
                                components[winner_components[winner.id]],
                                metadata_by_document,
                                works,
                            )["metadata"]
                        ),
                        ensure_ascii=False,
                    ).casefold()
                ]
            winners.sort(key=lambda row: row.id, reverse=True)
            return [
                _shared_document_json(
                    session,
                    grant,
                    winner,
                    components[winner_components[winner.id]],
                    metadata_by_document,
                    works,
                )
                for winner in winners[offset : offset + limit]
            ]

    @router.get("/library/shares/received/{share_id}/documents/{document_id}")
    def get_shared_library_document(
        share_id: str,
        document_id: int,
        response: Response,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            grant = _received_library_share(session, share_id, ctx)
            winner, members, metadata, works = _shared_document_component(
                session, grant, document_id
            )
            return _shared_document_json(session, grant, winner, members, metadata, works)

    @router.get("/library/shares/received/{share_id}/documents/{document_id}/file")
    def get_shared_library_document_file(
        share_id: str, document_id: int, ctx: AuthContext = Depends(require_session)
    ) -> Response:
        """Stream only verified PDF bytes through one active account grant."""
        with db_session() as session:
            grant = _received_library_share(session, share_id, ctx)
            winner, _members, _metadata, _works = _shared_document_component(
                session, grant, document_id
            )
            if not winner.checksum or not winner.storage_path:
                raise HTTPException(404, "shared Library paper has no stored PDF")
            content = LocalDocumentStore(get_settings().documents_dir).get(winner.checksum)
            if content is None or not content.startswith(b"%PDF-"):
                raise HTTPException(404, "shared Library paper has no stored PDF")
            return Response(
                content=content,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f'inline; filename="shared-paper-{winner.id}.pdf"',
                    "Cache-Control": "private, no-store",
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
                },
            )

    @router.get("/library/shares/received/{share_id}/documents/{document_id}/citations")
    def get_shared_library_document_citations(
        share_id: str,
        document_id: int,
        response: Response,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            grant = _received_library_share(session, share_id, ctx)
            winner, members, metadata_rows, works = _shared_document_component(
                session, grant, document_id
            )
            snapshot = _library_component_metadata(winner, members, metadata_rows, works)
            metadata = _shared_library_metadata(snapshot["metadata"])
            record = record_from_metadata(winner.id, metadata, internal_titles=(winner.work_id,))
            return {
                "document_id": record.document_id,
                "title": record.title,
                "metadata_revision": snapshot["revision"],
                "missing_fields": record.missing_fields,
                "citations": {
                    fmt: {"value": render_citation(record, fmt)} for fmt in CITATION_FORMATS
                },
            }

    @router.get("/library/shares/received/{share_id}/web-sources")
    def list_shared_library_web_sources(
        share_id: str,
        response: Response,
        q: str = Query(default="", max_length=200),
        entry_id: str = Query(default="", max_length=128),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=200),
        ctx: AuthContext = Depends(require_session),
    ) -> list[dict[str, Any]]:
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            grant = _received_library_share(session, share_id, ctx)
            statement = select(LibraryWebSourceRow).where(
                LibraryWebSourceRow.org_id == grant.org_id
            )
            if grant.project_id is not None:
                statement = statement.where(LibraryWebSourceRow.project_id == grant.project_id)
            if entry_id:
                statement = statement.where(LibraryWebSourceRow.public_id == entry_id)
            needle = q.strip().casefold()
            rows = list(session.scalars(statement.order_by(LibraryWebSourceRow.id.desc())).all())
            if needle:
                rows = [
                    row
                    for row in rows
                    if needle
                    in " ".join(
                        (
                            row.title,
                            row.site_name,
                            row.description,
                            row.selected_excerpt,
                            row.doi,
                        )
                    ).casefold()
                ]
            return [
                _shared_web_source_json(session, grant, row)
                for row in rows[offset : offset + limit]
            ]

    @router.get("/library/shares/received/{share_id}/web-sources/{source_id}")
    def get_shared_library_web_source(
        share_id: str,
        source_id: str,
        response: Response,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            grant = _received_library_share(session, share_id, ctx)
            row = _shared_web_source(session, grant, source_id)
            return _shared_web_source_json(session, grant, row)

    return router

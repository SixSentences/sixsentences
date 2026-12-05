"""Library service: citations routes (2 operations under /documents)."""

from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.library.helpers import (
    _library_component_metadata,
    _library_document_components,
)
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.documents import _owned_document
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    BrowserCapturedPaperMetadataRow,
    DocumentRow,
    Run,
    WorkRow,
    db_session,
)
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.reporting.library_citations import (
    CITATION_FORMATS,
    DOWNLOAD_FILENAMES,
    DOWNLOAD_MEDIA_TYPES,
    LibraryCitationFormat,
    LibraryCitationRecord,
    record_from_metadata,
    render_citation,
    render_citation_export,
)


class LibraryCitationExportRequest(BaseModel):
    """One bounded, org-private Library citation download."""

    model_config = ConfigDict(extra="forbid")
    document_ids: list[int] = Field(min_length=1, max_length=100)
    format: LibraryCitationFormat

    @field_validator("document_ids")
    @classmethod
    def validate_document_ids(cls, values: list[int]) -> list[int]:
        if any(value <= 0 for value in values):
            raise ValueError("document_ids must contain positive integers")
        return values


def _library_citation_snapshots(
    session: Session, document_ids: Sequence[int], ctx: AuthContext
) -> dict[int, tuple[LibraryCitationRecord, str]]:
    """Load the org Library once, then resolve every requested component."""
    requested_ids = list(dict.fromkeys(document_ids))
    for document_id in requested_ids:
        _owned_document(session, document_id, ctx)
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
    run_ids = {row.run_id for row in rows if row.run_id is not None}
    runs = {
        run.id: run
        for run in session.scalars(
            select(Run).where(Run.org_id == ctx.org_id, Run.id.in_(run_ids))
        ).all()
    }
    rows = [
        row
        for row in rows
        if row.run_id is None
        or ((run := runs.get(row.run_id)) is not None and _run_visible_to_user(run, ctx.user_id))
    ]
    row_ids = [row.id for row in rows]
    metadata_by_document = {
        row.document_id: row
        for row in session.scalars(
            select(BrowserCapturedPaperMetadataRow).where(
                BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                BrowserCapturedPaperMetadataRow.document_id.in_(row_ids),
            )
        ).all()
    }
    works = {
        row.id: row
        for row in session.scalars(
            select(WorkRow).where(WorkRow.id.in_([row.work_id for row in rows]))
        ).all()
    }
    winners, components = _library_document_components(rows, metadata_by_document, works)
    component_by_document = {
        member.id: component_id
        for component_id, members in components.items()
        for member in members
    }
    requested_components: dict[int, tuple[LibraryCitationRecord, str]] = {}
    result: dict[int, tuple[LibraryCitationRecord, str]] = {}
    for document_id in requested_ids:
        component_id = component_by_document.get(document_id)
        if component_id is None:
            raise HTTPException(404, "Library paper not found")
        citation = requested_components.get(component_id)
        if citation is None:
            winner = winners[component_id]
            snapshot = _library_component_metadata(
                winner, components[component_id], metadata_by_document, works
            )
            citation = (
                record_from_metadata(
                    winner.id,
                    snapshot["metadata"],
                    internal_titles=(winner.work_id,),
                ),
                str(snapshot["revision"]),
            )
            requested_components[component_id] = citation
        result[document_id] = citation
    return result


def build_router(ctx: AppContext) -> APIRouter:
    """Register the citations routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/documents/{document_id}/citations")
    def get_library_document_citations(
        document_id: int, response: Response, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Return every copy-ready citation for one exact Library paper."""
        response.headers["Cache-Control"] = "private, no-store"
        with db_session() as session:
            record, revision = _library_citation_snapshots(session, [document_id], ctx)[document_id]
        return {
            "document_id": record.document_id,
            "title": record.title,
            "metadata_revision": revision,
            "missing_fields": record.missing_fields,
            "citations": {fmt: {"value": render_citation(record, fmt)} for fmt in CITATION_FORMATS},
        }

    @router.post("/documents/citations/export")
    def export_library_document_citations(
        body: LibraryCitationExportRequest, ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        """Download one format for a bounded, atomically authorized selection."""
        records: list[LibraryCitationRecord] = []
        canonical_ids: set[int] = set()
        requested_ids = list(dict.fromkeys(body.document_ids))
        with db_session() as session:
            snapshots = _library_citation_snapshots(session, requested_ids, ctx)
            for document_id in requested_ids:
                record, _revision = snapshots[document_id]
                if record.document_id in canonical_ids:
                    continue
                canonical_ids.add(record.document_id)
                records.append(record)
        return Response(
            content=render_citation_export(records, body.format),
            media_type=DOWNLOAD_MEDIA_TYPES[body.format],
            headers={
                "Content-Disposition": f'attachment; filename="{DOWNLOAD_FILENAMES[body.format]}"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return router

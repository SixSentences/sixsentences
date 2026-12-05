"""Library service: enrichments routes (6 operations under /documents)."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.library.helpers import (
    _capture_canonical_hash,
    _capture_paper_identity_url,
    _capture_text,
    _library_component_metadata,
    _original_capture_url,
    _paper_enrichment_library_snapshot,
    _paper_enrichment_protected_fields,
)
from sixsentences_server.api.shared.auth import require_session
from sixsentences_server.api.shared.documents import (
    _LIBRARY_EXTRA_METADATA_FIELDS,
    _LIBRARY_PAPER_METADATA_LOCK,
    _capture_doi_identity,
    _capture_merge_metadata,
    _capture_transaction_lock,
)
from sixsentences_server.api.shared.http import _rate_limit_allowed
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import PaperEnrichmentRow, db_session
from sixsentences_server.core.ratelimit import build_rate_limiter
from sixsentences_server.documents.enrichment import metadata_value_is_missing, strong_identity
from sixsentences_server.jobs import cancel_paper_enrichment_jobs, enqueue_job

_paper_enrichment_limiter = build_rate_limiter(
    "paper-enrichment-user", max_hits=10, window_seconds=60.0
)


class PaperEnrichmentCreate(BaseModel):
    """One explicit, idempotent request to inspect an exact paper."""

    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=8, max_length=100, pattern="^[A-Za-z0-9][A-Za-z0-9_.:-]+$")


class PaperEnrichmentApply(BaseModel):
    """Apply the reviewed preview only against the revision it described."""

    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(min_length=71, max_length=71, pattern="^sha256:[a-f0-9]{64}$")


_LIBRARY_EDITABLE_METADATA_FIELDS = (
    "title",
    "authors",
    "abstract",
    "published_at",
    "doi",
    "source_url",
    "canonical_url",
    *_LIBRARY_EXTRA_METADATA_FIELDS,
)


def _paper_enrichment_json(row: PaperEnrichmentRow) -> dict[str, Any]:
    return {
        "id": row.public_id,
        "document_id": row.document_id,
        "status": row.status,
        "identity": {"kind": row.identity_kind, "value": row.identity_value},
        "source_revision": row.source_revision,
        "attempt_count": row.attempt_count,
        "retry_count": row.retry_count,
        "suggestions": list(row.suggestions or []),
        "sources": list(row.provider_receipts or []),
        "applied_fields": list(row.applied_fields or []),
        "error": {"code": row.error_code, "message": row.error_message} if row.error_code else None,
        "created_at": row.created_at.isoformat(),
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "applied_at": row.applied_at.isoformat() if row.applied_at else None,
    }


def _owned_paper_enrichment(
    session: Session,
    *,
    document_id: int,
    enrichment_id: str,
    ctx: AuthContext,
    lock: bool = False,
) -> PaperEnrichmentRow:
    statement = select(PaperEnrichmentRow).where(
        PaperEnrichmentRow.public_id == enrichment_id,
        PaperEnrichmentRow.org_id == ctx.org_id,
        PaperEnrichmentRow.user_id == ctx.user_id,
    )
    if lock:
        statement = statement.with_for_update()
    row = session.scalar(statement)
    if row is None:
        raise HTTPException(404, "paper enrichment not found")
    winner, members, _, _, _ = _paper_enrichment_library_snapshot(
        session, org_id=ctx.org_id, document_id=document_id
    )
    if row.document_id != winner.id or document_id not in {member.id for member in members}:
        raise HTTPException(404, "paper enrichment not found")
    return row


def _cancel_paper_enrichment_background_job(session: Session, row: PaperEnrichmentRow) -> None:
    cancel_paper_enrichment_jobs(session, [row.id])


def _paper_enrichment_rate_key(ctx: AuthContext) -> str:
    deployment = hashlib.sha256(get_settings().resolved_database_url.encode("utf-8")).hexdigest()[
        :16
    ]
    return f"{deployment}:user:{ctx.user_id}"


def _paper_enrichment_capacity_gate(
    session: Session,
    *,
    ctx: AuthContext,
    document_id: int,
    exclude_id: int | None = None,
) -> None:
    active_filter = [
        PaperEnrichmentRow.org_id == ctx.org_id,
        PaperEnrichmentRow.status.in_(("queued", "running")),
    ]
    if exclude_id is not None:
        active_filter.append(PaperEnrichmentRow.id != exclude_id)
    same_paper = session.scalar(
        select(PaperEnrichmentRow.id).where(
            *active_filter, PaperEnrichmentRow.document_id == document_id
        )
    )
    if same_paper is not None:
        raise HTTPException(
            409,
            detail={
                "code": "paper_enrichment_already_active",
                "message": "A metadata check is already active for this paper.",
            },
        )
    active_user_count = int(
        session.scalar(
            select(func.count(PaperEnrichmentRow.id)).where(
                *active_filter, PaperEnrichmentRow.user_id == ctx.user_id
            )
        )
        or 0
    )
    active_org_count = int(
        session.scalar(select(func.count(PaperEnrichmentRow.id)).where(*active_filter)) or 0
    )
    if active_user_count >= 2 or active_org_count >= 8:
        raise HTTPException(
            503,
            detail={
                "code": "paper_enrichment_capacity_busy",
                "message": "Metadata-check capacity is busy. Please retry shortly.",
            },
            headers={"Retry-After": "5"},
        )


def build_router(ctx: AppContext) -> APIRouter:
    """Register the enrichments routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/documents/{document_id}/enrichments", status_code=202)
    def start_paper_enrichment(
        document_id: int,
        body: PaperEnrichmentCreate,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Queue one exact-id lookup; no title-only discovery is permitted."""
        from sixsentences_server.api.library.jobs import _execute_paper_enrichment

        with db_session() as session:
            _capture_transaction_lock(
                session,
                ctx.org_id,
                f"paper-enrichment-org:{ctx.org_id}",
                f"paper-enrichment-user:{ctx.user_id}",
            )
            winner, members, metadata_rows, _, snapshot = _paper_enrichment_library_snapshot(
                session, org_id=ctx.org_id, document_id=document_id
            )
            _capture_transaction_lock(session, ctx.org_id, f"paper-enrichment-document:{winner.id}")
            identity = strong_identity(snapshot["metadata"], work_id=winner.work_id)
            if identity is None:
                raise HTTPException(
                    422,
                    detail={
                        "code": "paper_enrichment_strong_identity_required",
                        "message": "Add a DOI, arXiv ID, PMID or PMCID before searching. A title alone is intentionally never used.",
                    },
                )
            replay = session.scalar(
                select(PaperEnrichmentRow).where(
                    PaperEnrichmentRow.org_id == ctx.org_id,
                    PaperEnrichmentRow.user_id == ctx.user_id,
                    PaperEnrichmentRow.request_id == body.request_id,
                )
            )
            if replay is not None:
                if replay.document_id != winner.id:
                    raise HTTPException(
                        409,
                        detail={
                            "code": "paper_enrichment_request_conflict",
                            "message": "That request ID is already bound to another paper.",
                        },
                    )
                return _paper_enrichment_json(replay)
            active = session.scalar(
                select(PaperEnrichmentRow).where(
                    PaperEnrichmentRow.org_id == ctx.org_id,
                    PaperEnrichmentRow.user_id == ctx.user_id,
                    PaperEnrichmentRow.document_id == winner.id,
                    PaperEnrichmentRow.status.in_(("queued", "running")),
                )
            )
            if active is not None:
                return _paper_enrichment_json(active)
            if not _rate_limit_allowed(_paper_enrichment_limiter, _paper_enrichment_rate_key(ctx)):
                raise HTTPException(
                    429,
                    {
                        "code": "paper_enrichment_rate_limited",
                        "message": "Too many metadata checks. Please wait a minute.",
                    },
                    headers={"Retry-After": "60"},
                )
            _paper_enrichment_capacity_gate(session, ctx=ctx, document_id=winner.id)
            daily_count = int(
                session.scalar(
                    select(func.count(PaperEnrichmentRow.id)).where(
                        PaperEnrichmentRow.org_id == ctx.org_id,
                        PaperEnrichmentRow.user_id == ctx.user_id,
                        PaperEnrichmentRow.document_id == winner.id,
                        PaperEnrichmentRow.created_at >= datetime.now(UTC) - timedelta(days=1),
                    )
                )
                or 0
            )
            if daily_count >= 20:
                raise HTTPException(
                    429,
                    detail={
                        "code": "paper_enrichment_daily_limit",
                        "message": "This paper has already been checked 20 times today.",
                    },
                    headers={"Retry-After": "3600"},
                )
            row = PaperEnrichmentRow(
                org_id=ctx.org_id,
                user_id=ctx.user_id,
                document_id=winner.id,
                request_id=body.request_id,
                identity_kind=identity.kind,
                identity_value=identity.value,
                source_revision=snapshot["revision"],
                status="queued",
            )
            session.add(row)
            try:
                session.flush()
            except IntegrityError as exc:
                raise HTTPException(
                    409,
                    detail={
                        "code": "paper_enrichment_request_conflict",
                        "message": "That request ID is already in use.",
                    },
                ) from exc
            job_id = enqueue_job(
                background,
                _execute_paper_enrichment,
                row.id,
                session=session,
                timeout_seconds=120,
                max_attempts=1,
                queue_org_id=ctx.org_id,
                queue_priority=5,
            )
            row.background_job_id = job_id
            _paper_enrichment_protected_fields(members, metadata_rows)
            session.flush()
            return _paper_enrichment_json(row)

    @router.get("/documents/{document_id}/enrichments/latest")
    def latest_paper_enrichment(
        document_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            winner, _, _, _, _ = _paper_enrichment_library_snapshot(
                session, org_id=ctx.org_id, document_id=document_id
            )
            row = session.scalar(
                select(PaperEnrichmentRow)
                .where(
                    PaperEnrichmentRow.org_id == ctx.org_id,
                    PaperEnrichmentRow.user_id == ctx.user_id,
                    PaperEnrichmentRow.document_id == winner.id,
                )
                .order_by(PaperEnrichmentRow.id.desc())
            )
            return {"job": _paper_enrichment_json(row) if row is not None else None}

    @router.get("/documents/{document_id}/enrichments/{enrichment_id}")
    def get_paper_enrichment(
        document_id: int,
        enrichment_id: str,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            return _paper_enrichment_json(
                _owned_paper_enrichment(
                    session,
                    document_id=document_id,
                    enrichment_id=enrichment_id,
                    ctx=ctx,
                )
            )

    @router.post("/documents/{document_id}/enrichments/{enrichment_id}/cancel")
    def cancel_paper_enrichment(
        document_id: int,
        enrichment_id: str,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            _capture_transaction_lock(
                session,
                ctx.org_id,
                f"paper-enrichment-org:{ctx.org_id}",
                f"paper-enrichment-user:{ctx.user_id}",
            )
            winner, _, _, _, _ = _paper_enrichment_library_snapshot(
                session, org_id=ctx.org_id, document_id=document_id
            )
            _capture_transaction_lock(session, ctx.org_id, f"paper-enrichment-document:{winner.id}")
            row = _owned_paper_enrichment(
                session,
                document_id=document_id,
                enrichment_id=enrichment_id,
                ctx=ctx,
                lock=True,
            )
            if row.status not in {"queued", "running"}:
                return _paper_enrichment_json(row)
            _cancel_paper_enrichment_background_job(session, row)
            now = datetime.now(UTC)
            row.status = "cancelled"
            row.finished_at = now
            row.error_code = ""
            row.error_message = ""
            session.flush()
            return _paper_enrichment_json(row)

    @router.post("/documents/{document_id}/enrichments/{enrichment_id}/retry", status_code=202)
    def retry_paper_enrichment(
        document_id: int,
        enrichment_id: str,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        from sixsentences_server.api.library.jobs import _execute_paper_enrichment

        with db_session() as session:
            _capture_transaction_lock(
                session,
                ctx.org_id,
                f"paper-enrichment-org:{ctx.org_id}",
                f"paper-enrichment-user:{ctx.user_id}",
            )
            winner, _, _, _, snapshot = _paper_enrichment_library_snapshot(
                session, org_id=ctx.org_id, document_id=document_id
            )
            _capture_transaction_lock(session, ctx.org_id, f"paper-enrichment-document:{winner.id}")
            row = _owned_paper_enrichment(
                session,
                document_id=document_id,
                enrichment_id=enrichment_id,
                ctx=ctx,
                lock=True,
            )
            if row.status not in {"failed", "cancelled"}:
                raise HTTPException(409, "only a failed or cancelled check can be retried")
            if row.retry_count >= 3:
                raise HTTPException(
                    409,
                    detail={
                        "code": "paper_enrichment_retry_limit",
                        "message": "This check reached its retry limit. Start a new check.",
                    },
                )
            if snapshot["revision"] != row.source_revision:
                raise HTTPException(
                    409,
                    detail={
                        "code": "paper_enrichment_source_changed",
                        "message": "The paper metadata changed. Start a new check.",
                    },
                )
            if not _rate_limit_allowed(_paper_enrichment_limiter, _paper_enrichment_rate_key(ctx)):
                raise HTTPException(
                    429,
                    detail={
                        "code": "paper_enrichment_rate_limited",
                        "message": "Too many metadata checks. Please wait a minute.",
                    },
                    headers={"Retry-After": "60"},
                )
            _paper_enrichment_capacity_gate(
                session, ctx=ctx, document_id=winner.id, exclude_id=row.id
            )
            row.status = "queued"
            row.retry_count += 1
            row.error_code = ""
            row.error_message = ""
            row.started_at = None
            row.finished_at = None
            row.suggestions = []
            row.provider_receipts = []
            job_id = enqueue_job(
                background,
                _execute_paper_enrichment,
                row.id,
                session=session,
                timeout_seconds=120,
                max_attempts=1,
                queue_org_id=ctx.org_id,
                queue_priority=5,
            )
            row.background_job_id = job_id
            session.flush()
            return _paper_enrichment_json(row)

    @router.post("/documents/{document_id}/enrichments/{enrichment_id}/apply")
    def apply_paper_enrichment(
        document_id: int,
        enrichment_id: str,
        body: PaperEnrichmentApply,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Apply a reviewed preview with server-side fill-missing semantics."""
        with db_session() as session:
            _capture_transaction_lock(session, ctx.org_id, _LIBRARY_PAPER_METADATA_LOCK)
            row = _owned_paper_enrichment(
                session,
                document_id=document_id,
                enrichment_id=enrichment_id,
                ctx=ctx,
                lock=True,
            )
            if row.status == "applied":
                return {
                    "job": _paper_enrichment_json(row),
                    "changed_fields": list(row.applied_fields or []),
                }
            if row.status != "completed":
                raise HTTPException(409, "the metadata check is not ready to apply")
            winner, members, metadata_rows, works, snapshot = _paper_enrichment_library_snapshot(
                session, org_id=ctx.org_id, document_id=document_id
            )
            if (
                body.expected_revision != snapshot["revision"]
                or row.source_revision != snapshot["revision"]
            ):
                raise HTTPException(
                    409,
                    detail={
                        "code": "library_metadata_revision_conflict",
                        "message": "The paper changed after this preview. Start a new check.",
                        "current_revision": snapshot["revision"],
                    },
                )
            protected = _paper_enrichment_protected_fields(members, metadata_rows)
            target = metadata_rows.get(winner.id)
            if target is None:
                target = _capture_merge_metadata(session, winner)
                metadata_rows[winner.id] = target
            provenance = dict(target.provenance or {})
            bibliographic = dict(provenance.get("bibliographic") or {})
            field_provenance = dict(provenance.get("field_provenance") or {})
            effective = dict(snapshot["metadata"])
            changed_fields: list[str] = []
            now = datetime.now(UTC).isoformat()
            for suggestion in list(row.suggestions or [])[:32]:
                field = str(suggestion.get("field") or "")
                value = suggestion.get("value")
                if (
                    field not in _LIBRARY_EDITABLE_METADATA_FIELDS
                    or field in protected
                    or value in (None, "", [])
                    or (not metadata_value_is_missing(field, effective.get(field)))
                ):
                    continue
                if field == "title":
                    target.title = _capture_text(str(value), 500)
                elif field == "authors":
                    target.authors = [
                        _capture_text(str(author), 300)
                        for author in list(value)[:100]
                        if _capture_text(str(author), 300)
                    ]
                elif field == "abstract":
                    target.description = _capture_text(str(value), 20000)
                elif field == "published_at":
                    target.published_at = _capture_text(str(value), 40)
                elif field == "doi":
                    doi = _capture_doi_identity(str(value))
                    if not doi:
                        continue
                    target.doi = doi
                    target.doi_identity = doi
                elif field == "source_url":
                    target.source_url = _original_capture_url(str(value))
                elif field == "canonical_url":
                    canonical = _capture_paper_identity_url(str(value))
                    target.canonical_url = canonical
                    target.canonical_url_hash = _capture_canonical_hash(canonical)
                elif field == "selected_excerpt":
                    continue
                else:
                    bibliographic[field] = value
                source = dict(suggestion.get("source") or {})
                field_provenance[field] = {
                    "source": "paper_enrichment",
                    "provider": str(source.get("provider") or "openalex")[:40],
                    "url": str(source.get("url") or "")[:4000],
                    "confidence": float(suggestion.get("confidence") or 0.0),
                    "updated_at": now,
                }
                effective[field] = value
                changed_fields.append(field)
            if changed_fields:
                provenance["bibliographic"] = bibliographic
                provenance["field_provenance"] = field_provenance
                provenance["last_enriched_at"] = now
                target.provenance = provenance
                try:
                    session.flush()
                except IntegrityError as exc:
                    raise HTTPException(
                        409,
                        detail={
                            "code": "library_metadata_identity_conflict",
                            "message": "A proposed identifier already belongs to another Library paper. Nothing was applied.",
                        },
                    ) from exc
            row.status = "applied"
            row.applied_fields = changed_fields
            row.applied_at = datetime.now(UTC)
            session.flush()
            updated = _library_component_metadata(winner, members, metadata_rows, works)
            return {
                "job": _paper_enrichment_json(row),
                "changed_fields": changed_fields,
                "metadata": updated["metadata"],
                "metadata_revision": updated["revision"],
                "metadata_provenance": updated["field_provenance"],
            }

    return router

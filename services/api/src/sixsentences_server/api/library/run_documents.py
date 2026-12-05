"""Library service: run documents routes (3 operations under /runs)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.library.helpers import (
    _materialize_connector_batch,
    _owned_reference_connector,
    _sync_zotero_reference,
)
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.documents import DocumentCreate, _capture_year, _ingest_request
from sixsentences_server.api.shared.entitlements import _require_capability
from sixsentences_server.api.shared.runs import _owned_run
from sixsentences_server.connectors.references import reference_fingerprint, upsert_connector_items
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.credentials import CredentialError, decrypt_credential
from sixsentences_server.core.db import (
    BrowserCapturedPaperMetadataRow,
    DocumentRow,
    ReferenceConnectorItemRow,
    WorkRow,
    db_session,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.reporting.exports import (
    source_identifier_note,
    source_record_url,
    works_for_run,
)
from sixsentences_server.reporting.zotero import ZoteroClient, to_zotero_items


class ConnectorPush(BaseModel):
    included_only: bool = True


def build_router(ctx: AppContext) -> APIRouter:
    """Register the run documents routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/runs/{run_id}/documents", status_code=201)
    def upload_run_document(
        run_id: str, body: DocumentCreate, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Ingest a PDF (file or public link) into an existing run: it joins
        the run's sources and the chat can read, cite and display it."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            resolved_id = run.id
        return _ingest_request(body, ctx, resolved_id)

    @router.get("/runs/{run_id}/documents")
    def get_run_documents(
        run_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        """Acquisition ledger: what full text was sought, retrieved, and on what
        legal basis (principle 7). Tenant-scoped."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            docs = session.scalars(
                select(DocumentRow)
                .where(DocumentRow.run_id == run.id, DocumentRow.org_id == ctx.org_id)
                .order_by(DocumentRow.id)
            ).all()
            works = {
                w.id: w
                for w in session.scalars(
                    select(WorkRow).where(WorkRow.id.in_([d.work_id for d in docs]))
                ).all()
            }
            capture_metadata = {
                row.document_id: row
                for row in session.scalars(
                    select(BrowserCapturedPaperMetadataRow).where(
                        BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                        BrowserCapturedPaperMetadataRow.document_id.in_([doc.id for doc in docs]),
                    )
                ).all()
            }
            return [
                {
                    "id": d.id,
                    "work_id": d.work_id,
                    "title": capture_metadata[d.id].title
                    if d.id in capture_metadata and capture_metadata[d.id].title
                    else works[d.work_id].title
                    if d.work_id in works
                    else None,
                    "year": _capture_year(
                        capture_metadata[d.id].published_at,
                        works[d.work_id].year if d.work_id in works else None,
                    )
                    if d.id in capture_metadata
                    else works[d.work_id].year
                    if d.work_id in works
                    else None,
                    "authors": list(capture_metadata[d.id].authors or [])
                    if d.id in capture_metadata
                    else list((works[d.work_id].payload or {}).get("authors") or [])
                    if d.work_id in works
                    else [],
                    "doi": capture_metadata[d.id].doi
                    if d.id in capture_metadata
                    else works[d.work_id].doi
                    if d.work_id in works
                    else None,
                    "status": d.status,
                    "source": d.source,
                    "legal_basis": d.legal_basis,
                    "license": d.license,
                    "version": d.version,
                    "url": capture_metadata[d.id].source_url if d.id in capture_metadata else d.url,
                    "browser_capture": dict(capture_metadata[d.id].provenance or {})
                    if d.id in capture_metadata
                    else None,
                    "content_type": d.content_type,
                    "checksum": d.checksum,
                    "byte_size": d.byte_size,
                    "text_status": d.text_status,
                    "reason": d.reason,
                    "has_file": bool(d.checksum and d.storage_path),
                }
                for d in docs
            ]

    @router.post("/runs/{run_id}/reference-connectors/{connector_id}")
    def push_reference_connector(
        run_id: str,
        connector_id: str,
        body: ConnectorPush,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Publish a run to a connected Zotero library or Citavi exchange project."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            _require_capability(session, ctx, Capability.EXPERT_SEARCH)
            connector = _owned_reference_connector(session, connector_id, ctx)
            works = works_for_run(
                session, run.id, included_only=body.included_only, org_id=ctx.org_id
            )
            known = {
                row.fingerprint
                for row in session.scalars(
                    select(ReferenceConnectorItemRow).where(
                        ReferenceConnectorItemRow.connector_id == connector.id,
                        ReferenceConnectorItemRow.deleted.is_(False),
                    )
                ).all()
            }
            work_payloads = [
                {
                    "title": work.title,
                    "abstract": work.abstract or "",
                    "year": work.year,
                    "doi": work.doi or "",
                    "authors": work.authors,
                    "venue": work.venue or "",
                    "reference_type": work.work_type or "article",
                    "citation_key": "",
                    "keywords": ["SixSentences"],
                    "categories": [],
                    "notes": [source_identifier_note(work)] if source_identifier_note(work) else [],
                    "url": source_record_url(work),
                    "isbn": "",
                    "issn": "",
                    "attachments": [],
                }
                for work in works
            ]
            pending = [
                (work, payload)
                for work, payload in zip(works, work_payloads, strict=True)
                if reference_fingerprint(payload) not in known
            ]
            skipped = len(works) - len(pending)
            if connector.provider == "citavi":
                created, updated_count = upsert_connector_items(
                    session,
                    connector,
                    [(f"six:{work.id}", 1, payload) for work, payload in pending],
                )
                _materialize_connector_batch(session, connector)
                return {
                    "provider": "citavi",
                    "created": created,
                    "updated": updated_count,
                    "skipped": skipped,
                    "failed": 0,
                    "export_url": f"/reference-connectors/{connector.public_id}/export?format=ris",
                }
            try:
                key = decrypt_credential(connector.credential or "")
            except CredentialError as exc:
                raise HTTPException(503, str(exc)) from exc
            client = ZoteroClient(key, connector.library_type, connector.library_id)
            result = client.create_items(to_zotero_items([work for work, _ in pending]))
            sync = _sync_zotero_reference(session, connector)
            return {
                "provider": "zotero",
                "created": result.created,
                "updated": sync["updated"],
                "skipped": skipped,
                "failed": result.failed,
                "library": connector.library_id,
            }

    return router

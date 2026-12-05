"""Library service: references routes (9 operations under /reference-connectors, /zotero)."""

from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.library.helpers import (
    _materialize_connector_batch,
    _owned_reference_connector,
    _sync_zotero_reference,
)
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.entitlements import _require_capability
from sixsentences_server.config import get_settings
from sixsentences_server.connectors.openalex import OpenAlexClient
from sixsentences_server.connectors.references import (
    citavi_records,
    connector_records,
    mark_deleted,
    upsert_connector_items,
)
from sixsentences_server.connectors.refimport import parse_references
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.credentials import CredentialError, encrypt_credential
from sixsentences_server.core.db import (
    ImportBatchRow,
    ReferenceConnectorItemRow,
    ReferenceConnectorRow,
    db_session,
    new_public_id,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.corpus.duckdb_store import DuckDBCorpus
from sixsentences_server.pipeline.dedup import _normalize_title
from sixsentences_server.reporting.citavi import records_to_bibtex as records_to_citavi_bibtex
from sixsentences_server.reporting.citavi import records_to_endnote
from sixsentences_server.reporting.citavi import records_to_ris as records_to_citavi_ris
from sixsentences_server.reporting.zotero import ZoteroClient


class ZoteroCanaryRequest(BaseModel):
    """Read a Zotero library once to seed canary_ids (key never stored)."""

    api_key: str = Field(min_length=8, max_length=200)
    library_type: str = Field(pattern="^(user|group)$")
    library_id: str = Field(min_length=1, max_length=40)


class ZoteroConnectorCreate(BaseModel):
    name: str = Field(default="Zotero library", max_length=200)
    api_key: str = Field(min_length=8, max_length=300)
    library_type: str = Field(default="user", pattern="^(user|group)$")
    library_id: str = Field(min_length=1, max_length=64)
    collection_key: str = Field(default="", max_length=100)


class CitaviConnectorCreate(BaseModel):
    name: str = Field(default="Citavi project", min_length=1, max_length=200)


class CitaviConnectorImport(BaseModel):
    filename: str = Field(min_length=1, max_length=300)
    text: str = Field(min_length=1, max_length=8000000)
    replace: bool = True


def _connector_json(row: ReferenceConnectorRow) -> dict[str, Any]:
    config = dict(row.config or {})
    return {
        "id": row.public_id,
        "provider": row.provider,
        "name": row.name,
        "status": row.status,
        "library_type": row.library_type,
        "library_id": row.library_id,
        "collection_key": row.collection_key,
        "library_version": row.library_version,
        "item_count": row.item_count,
        "last_error": row.last_error,
        "last_synced_at": row.last_synced_at.isoformat() if row.last_synced_at else None,
        "collections": list(config.get("collections") or []),
        "import_batch_id": config.get("import_batch_id"),
        "created_at": row.created_at.isoformat(),
    }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the references routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/reference-connectors")
    def list_reference_connectors(
        ctx: AuthContext = Depends(require_auth),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            rows = session.scalars(
                select(ReferenceConnectorRow)
                .where(ReferenceConnectorRow.org_id == ctx.org_id)
                .order_by(ReferenceConnectorRow.created_at)
            ).all()
            return [_connector_json(row) for row in rows]

    @router.post("/reference-connectors/zotero", status_code=201)
    def create_zotero_connector(
        body: ZoteroConnectorCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            _require_capability(session, ctx, Capability.EXPERT_SEARCH)
        try:
            encrypted = encrypt_credential(body.api_key.strip())
        except CredentialError as exc:
            raise HTTPException(503, str(exc)) from exc
        probe = ZoteroClient(body.api_key, body.library_type, body.library_id)
        try:
            key_info = probe.key_info()
            page = probe.read_items(collection_key=body.collection_key, limit=1)
        except httpx.HTTPError as exc:
            raise HTTPException(422, "Zotero denied access to this library") from exc
        if key_info is None:
            raise HTTPException(422, "the Zotero API key is invalid")
        with db_session() as session:
            existing = session.scalar(
                select(ReferenceConnectorRow).where(
                    ReferenceConnectorRow.org_id == ctx.org_id,
                    ReferenceConnectorRow.provider == "zotero",
                    ReferenceConnectorRow.library_type == body.library_type,
                    ReferenceConnectorRow.library_id == body.library_id,
                    ReferenceConnectorRow.collection_key == body.collection_key,
                )
            )
            if existing is not None:
                raise HTTPException(409, "this Zotero library is already connected")
            connector = ReferenceConnectorRow(
                org_id=ctx.org_id,
                user_id=ctx.user_id,
                provider="zotero",
                name=body.name.strip() or "Zotero library",
                library_type=body.library_type,
                library_id=body.library_id.strip(),
                collection_key=body.collection_key.strip(),
                credential=encrypted,
                library_version=0,
                config={"key_access": key_info.get("access", {})},
            )
            session.add(connector)
            session.flush()
            del page
            sync = _sync_zotero_reference(session, connector)
            return {**_connector_json(connector), "sync": sync}

    @router.post("/reference-connectors/citavi", status_code=201)
    def create_citavi_connector(
        body: CitaviConnectorCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            _require_capability(session, ctx, Capability.EXPERT_SEARCH)
            connector = ReferenceConnectorRow(
                org_id=ctx.org_id,
                user_id=ctx.user_id,
                provider="citavi",
                name=body.name.strip(),
                library_type="project",
                library_id=new_public_id(),
                config={},
            )
            session.add(connector)
            session.flush()
            _materialize_connector_batch(session, connector)
            return _connector_json(connector)

    @router.post("/reference-connectors/{connector_id}/sync")
    def sync_reference_connector(
        connector_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            connector = _owned_reference_connector(session, connector_id, ctx)
            _require_capability(session, ctx, Capability.EXPERT_SEARCH)
            if connector.provider != "zotero":
                raise HTTPException(409, "Citavi syncs when a new project export is uploaded")
            sync = _sync_zotero_reference(session, connector)
            return {**_connector_json(connector), "sync": sync}

    @router.post("/reference-connectors/{connector_id}/import")
    def import_reference_connector(
        connector_id: str,
        body: CitaviConnectorImport,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        parsed = parse_references(body.filename, body.text)
        if not parsed:
            raise HTTPException(422, "no Citavi references found in this export")
        with db_session() as session:
            connector = _owned_reference_connector(session, connector_id, ctx)
            _require_capability(session, ctx, Capability.EXPERT_SEARCH)
            if connector.provider != "citavi":
                raise HTTPException(409, "file imports belong to a Citavi connector")
            records = citavi_records(parsed)
            created, updated_count = upsert_connector_items(session, connector, records)
            active_keys = {key for key, _, _ in records}
            deleted = 0
            if body.replace:
                stale = session.scalars(
                    select(ReferenceConnectorItemRow).where(
                        ReferenceConnectorItemRow.connector_id == connector.id,
                        ReferenceConnectorItemRow.deleted.is_(False),
                    )
                ).all()
                deleted = mark_deleted(
                    session,
                    connector.id,
                    [row.external_key for row in stale if row.external_key not in active_keys],
                )
            _materialize_connector_batch(session, connector)
            return {
                **_connector_json(connector),
                "sync": {
                    "created": created,
                    "updated": updated_count,
                    "deleted": deleted,
                    "item_count": connector.item_count,
                },
            }

    @router.get("/reference-connectors/{connector_id}/items")
    def reference_connector_items(
        connector_id: str,
        q: str = "",
        limit: int = 100,
        ctx: AuthContext = Depends(require_auth),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            connector = _owned_reference_connector(session, connector_id, ctx)
            records = connector_records(session, connector.id, bibliographic_only=False)
        needle = q.strip().lower()
        if needle:
            records = [
                row
                for row in records
                if needle
                in " ".join(
                    [
                        str(row.get("title") or ""),
                        " ".join(row.get("authors") or []),
                        " ".join(row.get("keywords") or []),
                    ]
                ).lower()
            ]
        return records[: max(1, min(limit, 500))]

    @router.get("/reference-connectors/{connector_id}/export")
    def export_reference_connector(
        connector_id: str, format: str = "ris", ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        renderers = {
            "ris": (
                records_to_citavi_ris,
                "ris",
                "application/x-research-info-systems",
            ),
            "bibtex": (records_to_citavi_bibtex, "bib", "application/x-bibtex"),
            "endnote": (records_to_endnote, "enw", "text/plain"),
        }
        if format not in renderers:
            raise HTTPException(400, "format must be ris, bibtex or endnote")
        with db_session() as session:
            connector = _owned_reference_connector(session, connector_id, ctx)
            records = connector_records(session, connector.id)
            renderer, extension, media_type = renderers[format]
            content = renderer(records)
            filename = f"{connector.provider}-{connector.public_id}.{extension}"
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.delete("/reference-connectors/{connector_id}")
    def delete_reference_connector(
        connector_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            connector = _owned_reference_connector(session, connector_id, ctx)
            config = dict(connector.config or {})
            session.execute(
                delete(ReferenceConnectorItemRow).where(
                    ReferenceConnectorItemRow.connector_id == connector.id
                )
            )
            batch_id = config.get("import_batch_id")
            if batch_id:
                batch = session.get(ImportBatchRow, int(batch_id))
                if batch is not None and batch.org_id == ctx.org_id:
                    session.delete(batch)
            session.delete(connector)
            return {"deleted": connector_id}

    @router.post("/zotero/canaries")
    def zotero_canaries(
        body: ZoteroCanaryRequest, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Resolve the caller's Zotero library to work ids for canary_ids:
        known must-hit papers that validate a query's recall. The key is used
        for this one read and never stored."""
        with db_session() as session:
            _require_capability(session, ctx, Capability.EXPERT_SEARCH)
        client = ZoteroClient(body.api_key, body.library_type, body.library_id)
        items = client.list_items()
        if not items:
            raise HTTPException(422, "the library returned no items (check the key and library id)")
        settings = get_settings()
        corpus = DuckDBCorpus(settings.corpus_dir)
        resolver = (
            OpenAlexClient(mailto=settings.openalex_mailto, api_key=settings.openalex_api_key)
            if settings.openalex_api_key
            else None
        )
        canary_ids: list[str] = []
        unresolved: list[dict[str, Any]] = []
        live_lookups = 0
        for item in items:
            work_id: str | None = None
            if item["doi"]:
                hits = corpus.lookup(doi=item["doi"], limit=1)
                if hits:
                    work_id = hits[0].id
                elif resolver is not None and live_lookups < 40:
                    live_lookups += 1
                    record = resolver.get_work(f"doi:{item['doi']}")
                    work_id = record.id if record is not None else None
            elif item["title"]:
                target = _normalize_title(item["title"])
                for hit in corpus.lookup(title=item["title"], limit=3):
                    if _normalize_title(hit.title) == target:
                        work_id = hit.id
                        break
            if work_id:
                canary_ids.append(work_id)
            else:
                unresolved.append(item)
        canary_ids = list(dict.fromkeys(canary_ids))
        return {
            "canary_ids": canary_ids,
            "resolved": len(canary_ids),
            "total_items": len(items),
            "unresolved": unresolved[:10],
            "note": "attach canary_ids to a new search; the run reports which of these known papers the query actually retrieved",
        }

    return router

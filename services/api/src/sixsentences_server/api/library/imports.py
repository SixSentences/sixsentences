"""Library service: imports routes (3 operations under /imports)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.entitlements import _require_capability
from sixsentences_server.connectors.refimport import parse_references
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import ImportBatchRow, db_session
from sixsentences_server.core.plans import Capability


class ImportCreate(BaseModel):
    """An uploaded reference export (RIS or BibTeX) as plain text."""

    filename: str = Field(default="references.ris", max_length=300)
    label: str = Field(default="", max_length=200)
    text: str = Field(min_length=1, max_length=8000000)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the imports routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/imports", status_code=201)
    def create_import(
        body: ImportCreate, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Parse an RIS/BibTeX export into a batch of records. Attach the
        batch to a new search (import_batch_ids) and it joins identification
        as its own database arm, with a PRISMA-S entry."""
        with db_session() as session:
            _require_capability(session, ctx, Capability.EXPERT_SEARCH)
        parsed = parse_references(body.filename, body.text)
        if not parsed:
            raise HTTPException(422, "no records found — is this a RIS or BibTeX export?")
        with db_session() as session:
            row = ImportBatchRow(
                org_id=ctx.org_id,
                label=body.label.strip(),
                filename=body.filename.strip(),
                records=parsed,
                count=len(parsed),
            )
            session.add(row)
            session.flush()
            return {
                "id": row.id,
                "label": row.label or row.filename,
                "filename": row.filename,
                "count": row.count,
            }

    @router.get("/imports")
    def list_imports(ctx: AuthContext = Depends(require_auth)) -> list[dict[str, Any]]:
        with db_session() as session:
            rows = session.scalars(
                select(ImportBatchRow)
                .where(ImportBatchRow.org_id == ctx.org_id)
                .order_by(ImportBatchRow.created_at.desc())
            ).all()
            return [
                {
                    "id": r.id,
                    "label": r.label or r.filename,
                    "filename": r.filename,
                    "count": r.count,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]

    @router.delete("/imports/{batch_id}")
    def delete_import(batch_id: int, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            row = session.get(ImportBatchRow, batch_id)
            if row is None or row.org_id != ctx.org_id:
                raise HTTPException(404, "import batch not found")
            session.delete(row)
        return {"ok": True}

    return router

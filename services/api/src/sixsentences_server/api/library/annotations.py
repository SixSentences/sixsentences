"""Library service: annotations routes (4 operations under /documents)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.documents import _owned_document
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import DocumentAnnotationRow, User, db_session


class DocumentAnnotationCreate(BaseModel):
    page: int = Field(ge=1, le=2000)
    quote: str = Field(default="", max_length=4000)
    note: str = Field(default="", max_length=4000)
    source: str = Field(default="user", pattern="^(user|assistant)$")
    color: str = Field(default="moss", pattern="^(moss|amber|rose|blue)$")


class DocumentAnnotationPatch(BaseModel):
    note: str | None = Field(default=None, max_length=4000)
    color: str | None = Field(default=None, pattern="^(moss|amber|rose|blue)$")


def _annotation_json(row: DocumentAnnotationRow, user: User | None) -> dict[str, Any]:
    return {
        "id": row.id,
        "document_id": row.document_id,
        "page": row.page,
        "quote": row.quote,
        "note": row.note,
        "source": row.source,
        "color": row.color,
        "author": "SixSentences AI"
        if row.source == "assistant"
        else user.email
        if user
        else "Workspace member",
        "created_at": row.created_at.isoformat(),
    }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the annotations routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/documents/{document_id}/annotations")
    def list_document_annotations(
        document_id: int, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            _owned_document(session, document_id, ctx)
            rows = session.scalars(
                select(DocumentAnnotationRow)
                .where(
                    DocumentAnnotationRow.org_id == ctx.org_id,
                    DocumentAnnotationRow.document_id == document_id,
                )
                .order_by(DocumentAnnotationRow.page, DocumentAnnotationRow.id)
            ).all()
            users = {
                user.id: user
                for user in session.scalars(
                    select(User).where(User.id.in_([r.user_id for r in rows if r.user_id]))
                ).all()
            }
            return [
                _annotation_json(row, users.get(row.user_id) if row.user_id is not None else None)
                for row in rows
            ]

    @router.post("/documents/{document_id}/annotations", status_code=201)
    def create_document_annotation(
        document_id: int,
        body: DocumentAnnotationCreate,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        quote = body.quote.strip()
        note = body.note.strip()
        if not quote and (not note):
            raise HTTPException(422, "a comment or highlighted passage is required")
        if quote and len(quote) < 3:
            raise HTTPException(422, "highlighted passages must contain at least 3 characters")
        with db_session() as session:
            _owned_document(session, document_id, ctx)
            row = DocumentAnnotationRow(
                org_id=ctx.org_id,
                document_id=document_id,
                user_id=ctx.user_id,
                source=body.source,
                page=body.page,
                quote=quote,
                note=note,
                color=body.color,
            )
            session.add(row)
            session.flush()
            user = session.get(User, ctx.user_id)
            return _annotation_json(row, user)

    @router.patch("/documents/{document_id}/annotations/{annotation_id}")
    def update_document_annotation(
        document_id: int,
        annotation_id: int,
        body: DocumentAnnotationPatch,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        with db_session() as session:
            _owned_document(session, document_id, ctx)
            row = session.get(DocumentAnnotationRow, annotation_id)
            if row is None or row.org_id != ctx.org_id or row.document_id != document_id:
                raise HTTPException(404, "annotation not found")
            if body.note is not None:
                row.note = body.note.strip()
            if body.color is not None:
                row.color = body.color
            session.flush()
            return _annotation_json(row, session.get(User, row.user_id) if row.user_id else None)

    @router.delete("/documents/{document_id}/annotations/{annotation_id}", status_code=204)
    def delete_document_annotation(
        document_id: int, annotation_id: int, ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        with db_session() as session:
            _owned_document(session, document_id, ctx)
            row = session.get(DocumentAnnotationRow, annotation_id)
            if row is None or row.org_id != ctx.org_id or row.document_id != document_id:
                raise HTTPException(404, "annotation not found")
            session.delete(row)
        return Response(status_code=204)

    return router

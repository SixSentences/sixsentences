"""Writing service: public routes (5 operations under /public)."""

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.http import _throttle
from sixsentences_server.api.writing.helpers import (
    WriterCommentCreate,
    _comment_json,
    _new_comment,
    _writer_pdf_path,
)
from sixsentences_server.core.auth import verify_password
from sixsentences_server.core.db import (
    WriterCommentRow,
    WriterDocumentRow,
    WriterShareRow,
    db_session,
)


class PublicWriterAccessCreate(BaseModel):
    password: str = Field(default="", max_length=120)


def _public_share(
    session: Session, token: str, password: str
) -> tuple[WriterShareRow, WriterDocumentRow]:
    share = session.scalar(select(WriterShareRow).where(WriterShareRow.token == token))
    if share is None:
        raise HTTPException(404, "this share link is not active")
    if share.password_hash and (not (password and verify_password(password, share.password_hash))):
        raise HTTPException(401, "incorrect share password")
    doc = session.get(WriterDocumentRow, share.document_id)
    assert doc is not None
    return (share, doc)


def _mark_public_share_no_store(response: Response) -> None:
    """Keep capability-link manuscript data out of browser and proxy caches."""
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"


def build_router(ctx: AppContext) -> APIRouter:
    """Register the public routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)
    _public_read_limiter = ctx.public_read_limiter
    _survey_response_limiter = ctx.survey_response_limiter

    @router.get("/public/writer/{token}")
    def public_writer_share(token: str, request: Request, response: Response) -> dict[str, Any]:
        _throttle(_public_read_limiter, request)
        _mark_public_share_no_store(response)
        with db_session() as session:
            share = session.scalar(select(WriterShareRow).where(WriterShareRow.token == token))
            if share is None:
                raise HTTPException(404, "this share link is not active")
            doc = session.get(WriterDocumentRow, share.document_id)
            assert doc is not None
            return {
                "title": "Protected manuscript" if share.password_hash else doc.title,
                "password_protected": bool(share.password_hash),
                "updated_at": doc.updated_at.isoformat(),
            }

    @router.post("/public/writer/{token}/access")
    def access_public_writer(
        token: str, body: PublicWriterAccessCreate, request: Request, response: Response
    ) -> dict[str, Any]:
        _throttle(_survey_response_limiter, request)
        _mark_public_share_no_store(response)
        with db_session() as session:
            _share, doc = _public_share(session, token, body.password)
            return {"ok": True, "title": doc.title}

    @router.get("/public/writer/{token}/pdf")
    def public_writer_pdf(token: str, request: Request) -> Response:
        _throttle(_public_read_limiter, request)
        password = request.headers.get("x-share-password", "")
        with db_session() as session:
            _share, doc = _public_share(session, token, password)
            resolved_id = doc.id
            compile_status = doc.compile_status
        if compile_status != "ok":
            raise HTTPException(409, "the manuscript source needs a fresh compile")
        path = _writer_pdf_path(resolved_id)
        if not path.exists():
            raise HTTPException(409, "the manuscript is not compiled yet")
        response = Response(content=path.read_bytes(), media_type="application/pdf")
        _mark_public_share_no_store(response)
        return response

    @router.get("/public/writer/{token}/comments")
    def public_writer_comments(
        token: str, request: Request, response: Response
    ) -> list[dict[str, Any]]:
        _throttle(_public_read_limiter, request)
        _mark_public_share_no_store(response)
        password = request.headers.get("x-share-password", "")
        with db_session() as session:
            share, _doc = _public_share(session, token, password)
            rows = session.scalars(
                select(WriterCommentRow)
                .where(WriterCommentRow.share_id == share.id)
                .order_by(WriterCommentRow.id)
            ).all()
            return [_comment_json(row) for row in rows]

    @router.post("/public/writer/{token}/comments", status_code=201)
    def create_public_writer_comment(
        token: str, body: WriterCommentCreate, request: Request, response: Response
    ) -> dict[str, Any]:
        _throttle(_survey_response_limiter, request)
        _mark_public_share_no_store(response)
        with db_session() as session:
            share, doc = _public_share(session, token, body.password)
            row = _new_comment(
                org_id=share.org_id, document_id=doc.id, share_id=share.id, body=body
            )
            session.add(row)
            session.flush()
            return _comment_json(row)

    return router

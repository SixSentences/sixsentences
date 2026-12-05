"""Writing service: collaboration routes (12 operations under /writer)."""

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.writer import _owned_writer_doc, _writer_role
from sixsentences_server.api.writing.helpers import WriterCommentCreate, _comment_json, _new_comment
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext, hash_password
from sixsentences_server.core.db import (
    User,
    WriterCollaboratorRow,
    WriterCommentRow,
    WriterPresenceRow,
    WriterShareRow,
    db_session,
)
from sixsentences_server.writer.project_import import LatexProjectImportError, safe_project_path


class WriterCollaboratorSet(BaseModel):
    user_id: int = Field(ge=1)
    role: str = Field(pattern="^(editor|reviewer|viewer|none)$")


class WriterPresenceUpdate(BaseModel):
    path: str = Field(default="main.tex", min_length=1, max_length=300)
    line: int = Field(default=1, ge=1, le=1000000)
    mode: str = Field(default="source", pattern="^(source|preview|chat|log)$")


class WriterShareCreate(BaseModel):
    password: str = Field(default="", max_length=120)


class WriterSharePasswordCreate(BaseModel):
    password: str = Field(min_length=8, max_length=120)


def _writer_share_json(share: WriterShareRow | None, session: Session) -> dict[str, Any]:
    total = open_count = 0
    if share is not None:
        total = (
            session.scalar(
                select(func.count(WriterCommentRow.id)).where(WriterCommentRow.share_id == share.id)
            )
            or 0
        )
        open_count = (
            session.scalar(
                select(func.count(WriterCommentRow.id)).where(
                    WriterCommentRow.share_id == share.id,
                    WriterCommentRow.status == "open",
                )
            )
            or 0
        )
    return {
        "shared": share is not None,
        "token": share.token if share else None,
        "url": f"{get_settings().app_url}/w/{share.token}" if share else None,
        "password_protected": bool(share and share.password_hash),
        "comments": total,
        "open_comments": open_count,
    }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the collaboration routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/writer/{doc_id}/collaborators")
    def writer_collaborators(
        doc_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            users = session.scalars(
                select(User).where(User.org_id == ctx.org_id).order_by(User.id)
            ).all()
            overrides = {
                row.user_id: row.role
                for row in session.scalars(
                    select(WriterCollaboratorRow).where(WriterCollaboratorRow.document_id == doc.id)
                ).all()
            }
            members = []
            for user in users:
                if user.role == "owner" or user.id == doc.created_by:
                    role = "owner"
                else:
                    role = overrides.get(user.id, "none")
                members.append(
                    {
                        "user_id": user.id,
                        "email": user.email,
                        "name": user.first_name,
                        "role": role,
                        "is_active": user.is_active,
                        "fixed": role == "owner",
                    }
                )
            return {
                "my_role": _writer_role(session, doc, ctx),
                "can_manage": _writer_role(session, doc, ctx) == "owner",
                "members": members,
            }

    @router.put("/writer/{doc_id}/collaborators")
    def set_writer_collaborator(
        doc_id: str,
        body: WriterCollaboratorSet,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="owner")
            user = session.get(User, body.user_id)
            if user is None or user.org_id != ctx.org_id:
                raise HTTPException(404, "workspace member not found")
            if user.role == "owner" or user.id == doc.created_by:
                raise HTTPException(409, "manuscript owners cannot be downgraded")
            row = session.scalar(
                select(WriterCollaboratorRow).where(
                    WriterCollaboratorRow.document_id == doc.id,
                    WriterCollaboratorRow.user_id == user.id,
                )
            )
            if body.role == "none":
                if row is not None:
                    session.delete(row)
                return {
                    "user_id": user.id,
                    "email": user.email,
                    "name": user.first_name,
                    "role": "none",
                    "is_active": user.is_active,
                    "fixed": False,
                }
            if row is None:
                row = WriterCollaboratorRow(
                    org_id=ctx.org_id,
                    document_id=doc.id,
                    user_id=user.id,
                    role=body.role,
                    added_by=ctx.user_id,
                )
                session.add(row)
            else:
                row.role = body.role
                row.added_by = ctx.user_id
            return {
                "user_id": user.id,
                "email": user.email,
                "name": user.first_name,
                "role": row.role,
                "is_active": user.is_active,
                "fixed": False,
            }

    @router.get("/writer/{doc_id}/presence")
    def writer_presence(
        doc_id: str, ctx: AuthContext = Depends(require_session)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            active_since = datetime.now(UTC) - timedelta(seconds=35)
            rows = session.execute(
                select(WriterPresenceRow, User)
                .join(User, User.id == WriterPresenceRow.user_id)
                .where(
                    WriterPresenceRow.document_id == doc.id,
                    WriterPresenceRow.last_seen_at >= active_since,
                )
                .order_by(WriterPresenceRow.last_seen_at.desc())
            ).all()
            return [
                {
                    "user_id": presence.user_id,
                    "email": user.email,
                    "name": user.first_name,
                    "path": presence.path,
                    "line": presence.line,
                    "mode": presence.mode,
                    "role": _writer_role(
                        session,
                        doc,
                        AuthContext(
                            user_id=user.id,
                            org_id=user.org_id,
                            token_id=ctx.token_id,
                            role=user.role,
                            email=user.email,
                        ),
                    ),
                    "self": presence.user_id == ctx.user_id,
                    "last_seen_at": presence.last_seen_at.isoformat(),
                }
                for presence, user in rows
            ]

    @router.post("/writer/{doc_id}/presence")
    def update_writer_presence(
        doc_id: str,
        body: WriterPresenceUpdate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        try:
            path = safe_project_path(body.path)
        except LatexProjectImportError as exc:
            raise HTTPException(422, str(exc)) from exc
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            row = session.scalar(
                select(WriterPresenceRow).where(
                    WriterPresenceRow.document_id == doc.id,
                    WriterPresenceRow.user_id == ctx.user_id,
                )
            )
            if row is None:
                row = WriterPresenceRow(org_id=ctx.org_id, document_id=doc.id, user_id=ctx.user_id)
                session.add(row)
            row.path = path
            row.line = body.line
            row.mode = body.mode
            row.last_seen_at = datetime.now(UTC)
            return {"ok": True, "last_seen_at": row.last_seen_at.isoformat()}

    @router.get("/writer/{doc_id}/share")
    def get_writer_share(doc_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            share = session.scalar(
                select(WriterShareRow).where(WriterShareRow.document_id == doc.id)
            )
            return _writer_share_json(share, session)

    @router.post("/writer/{doc_id}/share", status_code=201)
    def create_writer_share(
        doc_id: str,
        body: WriterShareCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="owner")
            share = session.scalar(
                select(WriterShareRow).where(WriterShareRow.document_id == doc.id)
            )
            if share is None:
                share = WriterShareRow(
                    org_id=ctx.org_id, document_id=doc.id, created_by=ctx.user_id
                )
                session.add(share)
            if body.password:
                if len(body.password) < 8:
                    raise HTTPException(422, "the password needs at least 8 characters")
                share.password_hash = hash_password(body.password)
            session.flush()
            return _writer_share_json(share, session)

    @router.delete("/writer/{doc_id}/share")
    def delete_writer_share(
        doc_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="owner")
            share = session.scalar(
                select(WriterShareRow).where(WriterShareRow.document_id == doc.id)
            )
            if share is not None:
                session.execute(
                    delete(WriterCommentRow).where(WriterCommentRow.share_id == share.id)
                )
                session.delete(share)
            return {"ok": True}

    @router.put("/writer/{doc_id}/share/password")
    def set_writer_share_password(
        doc_id: str,
        body: WriterSharePasswordCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="owner")
            share = session.scalar(
                select(WriterShareRow).where(WriterShareRow.document_id == doc.id)
            )
            if share is None:
                raise HTTPException(409, "create the share link first")
            share.password_hash = hash_password(body.password)
            session.flush()
            return _writer_share_json(share, session)

    @router.delete("/writer/{doc_id}/share/password")
    def remove_writer_share_password(
        doc_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="owner")
            share = session.scalar(
                select(WriterShareRow).where(WriterShareRow.document_id == doc.id)
            )
            if share is None:
                raise HTTPException(409, "create the share link first")
            share.password_hash = ""
            session.flush()
            return _writer_share_json(share, session)

    @router.get("/writer/{doc_id}/comments")
    def writer_comments(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            rows = session.scalars(
                select(WriterCommentRow)
                .where(WriterCommentRow.document_id == doc.id)
                .order_by(WriterCommentRow.id)
            ).all()
            return [_comment_json(row) for row in rows]

    @router.post("/writer/{doc_id}/comments", status_code=201)
    def create_writer_comment(
        doc_id: str,
        body: WriterCommentCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Add an author's own general or PDF-anchored manuscript note."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="reviewer")
            share = session.scalar(
                select(WriterShareRow).where(WriterShareRow.document_id == doc.id)
            )
            row = _new_comment(
                org_id=ctx.org_id,
                document_id=doc.id,
                share_id=share.id if share else None,
                body=body,
                author_label=ctx.first_name or "Author",
                author_key=f"user:{ctx.user_id}",
            )
            session.add(row)
            session.flush()
            return _comment_json(row)

    @router.post("/writer/{doc_id}/comments/{comment_id}/resolve")
    def resolve_writer_comment(
        doc_id: str, comment_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="reviewer")
            row = session.get(WriterCommentRow, comment_id)
            if row is None or row.document_id != doc.id:
                raise HTTPException(404, "comment not found")
            if row.status == "open":
                row.status = "resolved"
                row.resolved_at = datetime.now(UTC)
            else:
                row.status = "open"
                row.resolved_at = None
            session.flush()
            return _comment_json(row)

    return router

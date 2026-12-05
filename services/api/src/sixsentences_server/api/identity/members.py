"""Identity service: members routes (2 operations under /orgs)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_owner, require_session
from sixsentences_server.api.shared.entitlements import _http_402
from sixsentences_server.core.auth import AuthContext, AuthError, add_member
from sixsentences_server.core.db import Org, User, db_session
from sixsentences_server.core.entitlements import EntitlementError, check_can_add_member


class MemberCreate(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(min_length=8, max_length=200)
    role: str = Field(default="member", max_length=20)
    name: str = Field(default="", max_length=80)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the members routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/orgs/current/users")
    def list_members(
        ctx: AuthContext = Depends(require_session),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            users = session.scalars(
                select(User).where(User.org_id == ctx.org_id).order_by(User.id)
            ).all()
            return [
                {"id": u.id, "email": u.email, "role": u.role, "is_active": u.is_active}
                for u in users
            ]

    @router.post("/orgs/current/users", status_code=201)
    def create_member(
        body: MemberCreate, ctx: AuthContext = Depends(require_owner)
    ) -> dict[str, Any]:
        with db_session() as session:
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_can_add_member(session, org)
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            try:
                user = add_member(
                    session, ctx.org_id, body.email, body.password, body.role, body.name
                )
            except AuthError as exc:
                raise HTTPException(400, str(exc)) from exc
            return {"id": user.id, "email": user.email, "role": user.role}

    return router

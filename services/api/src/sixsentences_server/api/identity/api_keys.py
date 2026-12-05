"""Identity service: api keys routes (4 operations under /auth)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_session
from sixsentences_server.api.shared.entitlements import _http_402
from sixsentences_server.core.auth import (
    API_KEY_EXPIRY_DAYS,
    API_KEY_SCOPE_CATALOG,
    PRODUCT_ONLY_API_KEY_SCOPES,
    AuthContext,
    AuthError,
    create_api_key,
    normalize_api_scopes,
    revoke_token,
)
from sixsentences_server.core.db import AuthToken, Org, User, db_session
from sixsentences_server.core.entitlements import EntitlementError, check_feature


class ApiKeyCreate(BaseModel):
    name: str = Field(default="", max_length=80)
    scopes: list[str] = Field(default_factory=lambda: ["research:read"], min_length=1, max_length=6)
    expires_in_days: int = 90


def build_router(ctx: AppContext) -> APIRouter:
    """Register the api keys routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/auth/api-keys", status_code=201)
    def new_api_key(
        body: ApiKeyCreate,
        response: Response,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        if set(body.scopes or ()) & PRODUCT_ONLY_API_KEY_SCOPES:
            raise HTTPException(422, "product device scopes are issued only by pairing")
        with db_session() as session:
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_feature(org, "api_access")
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            user = session.get(User, ctx.user_id)
            if user is None:
                raise HTTPException(404, "user not found")
            if body.expires_in_days not in API_KEY_EXPIRY_DAYS:
                raise HTTPException(422, "expires_in_days must be 30, 90, 180 or 365")
            try:
                scopes = normalize_api_scopes(body.scopes)
                raw = create_api_key(
                    session,
                    user,
                    body.name,
                    scopes=scopes,
                    expires_in_days=body.expires_in_days,
                )
            except AuthError as exc:
                raise HTTPException(422, str(exc)) from exc
        return {
            "api_key": raw,
            "scopes": list(scopes),
            "expires_in_days": body.expires_in_days,
            "note": "store this now; it is not retrievable later",
        }

    @router.get("/auth/api-key-scopes")
    def api_key_scopes(
        _ctx: AuthContext = Depends(require_session),
    ) -> list[dict[str, str]]:
        return [
            {"id": scope, **metadata}
            for scope, metadata in API_KEY_SCOPE_CATALOG.items()
            if scope not in PRODUCT_ONLY_API_KEY_SCOPES
        ]

    @router.get("/auth/api-keys")
    def list_api_keys(
        ctx: AuthContext = Depends(require_session),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            keys = session.scalars(
                select(AuthToken)
                .where(
                    AuthToken.org_id == ctx.org_id,
                    AuthToken.user_id == ctx.user_id,
                    AuthToken.kind == "api_key",
                )
                .order_by(AuthToken.id)
            ).all()
            return [
                {
                    "id": k.id,
                    "name": k.name,
                    "prefix": k.prefix,
                    "scopes": list(normalize_api_scopes(k.scopes)),
                    "expires_at": k.expires_at.isoformat() if k.expires_at else None,
                    "created_at": k.created_at.isoformat(),
                    "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
                    "revoked": k.revoked_at is not None,
                }
                for k in keys
            ]

    @router.delete("/auth/api-keys/{token_id}")
    def delete_api_key(
        token_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            token = session.get(AuthToken, token_id)
            if (
                token is None
                or token.org_id != ctx.org_id
                or token.user_id != ctx.user_id
                or (token.kind != "api_key")
                or (token.revoked_at is not None)
            ):
                raise HTTPException(404, "key not found")
            if not revoke_token(session, ctx.org_id, token_id):
                raise HTTPException(404, "key not found")
            return {"revoked": token_id}

    return router

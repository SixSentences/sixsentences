"""Identity service: devices routes (5 operations under /browser-capture)."""

import unicodedata
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import (
    PRODUCT_ONLY_API_KEY_SCOPES,
    AuthContext,
    AuthError,
    create_capture_code,
    exchange_capture_code,
)
from sixsentences_server.core.db import AuthToken, db_session


class BrowserCapturePairCreate(BaseModel):
    code_challenge: str = Field(min_length=43, max_length=43, pattern="^[A-Za-z0-9_-]+$")
    state: str = Field(min_length=16, max_length=128, pattern="^[A-Za-z0-9._~-]+$")
    device_name: str = Field(default="Chrome", max_length=120)
    redirect_uri: str = Field(min_length=20, max_length=500)


class BrowserCapturePairExchange(BaseModel):
    code: str = Field(min_length=20, max_length=200)
    code_verifier: str = Field(min_length=43, max_length=128, pattern="^[A-Za-z0-9._~-]+$")
    state: str = Field(min_length=16, max_length=128, pattern="^[A-Za-z0-9._~-]+$")


def _capture_redirect_allowed(value: str) -> bool:
    configured = {
        item.strip()
        for item in get_settings().browser_capture_redirect_uris.split(",")
        if item.strip()
    }
    return value in configured


def _capture_device_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    visible = "".join(
        " " if character.isspace() or unicodedata.category(character).startswith("C") else character
        for character in normalized
    )
    return " ".join(visible.split()).strip()[:120] or "Chrome"


def build_router(ctx: AppContext) -> APIRouter:
    """Register the devices routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/browser-capture/pair")
    def pair_browser_capture(
        body: BrowserCapturePairCreate,
        response: Response,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Approve one exact chrome.identity callback with PKCE and state."""
        if not _capture_redirect_allowed(body.redirect_uri):
            raise HTTPException(422, "this Browser Capture redirect URI is not allowed")
        response.headers["Cache-Control"] = "no-store"
        with db_session() as session:
            code = create_capture_code(
                session,
                ctx.user_id,
                body.code_challenge,
                body.state,
                _capture_device_name(body.device_name),
            )
        separator = "&" if "?" in body.redirect_uri else "?"
        callback_url = (
            f"{body.redirect_uri}{separator}{urlencode({'code': code, 'state': body.state})}"
        )
        return {
            "callback_url": callback_url,
            "state": body.state,
            "expires_in_seconds": 300,
        }

    @router.post("/browser-capture/pair/exchange")
    def exchange_browser_capture(
        body: BrowserCapturePairExchange, response: Response
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        try:
            with db_session() as session:
                api_key = exchange_capture_code(session, body.code, body.code_verifier, body.state)
        except AuthError as exc:
            raise HTTPException(409, str(exc)) from exc
        if api_key is None:
            raise HTTPException(401, "pairing code is invalid, expired or already used")
        return {"api_key": api_key, "scopes": ["capture:write"], "expires_in_days": 90}

    @router.post("/browser-capture/device/revoke", status_code=204)
    def revoke_current_browser_capture(
        ctx: AuthContext = Depends(require_auth),
    ) -> Response:
        if ctx.token_kind != "api_key" or not set(ctx.api_scopes) <= PRODUCT_ONLY_API_KEY_SCOPES:
            raise HTTPException(403, "this endpoint is for a paired product device")
        with db_session() as session:
            token = session.get(AuthToken, ctx.token_id)
            if token is None or token.user_id != ctx.user_id or token.org_id != ctx.org_id:
                raise HTTPException(404, "device credential not found")
            token.revoked_at = datetime.now(UTC)
        return Response(status_code=204)

    @router.get("/browser-capture/devices")
    def browser_capture_devices(
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            rows = session.scalars(
                select(AuthToken)
                .where(
                    AuthToken.org_id == ctx.org_id,
                    AuthToken.user_id == ctx.user_id,
                    AuthToken.kind == "api_key",
                    AuthToken.revoked_at.is_(None),
                )
                .order_by(AuthToken.id.desc())
            ).all()
            return {
                "devices": [
                    {
                        "id": row.id,
                        "name": row.name,
                        "prefix": row.prefix,
                        "created_at": row.created_at.isoformat(),
                        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
                        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
                    }
                    for row in rows
                    if set(row.scopes or ()) == {"capture:write"}
                ]
            }

    @router.delete("/browser-capture/devices/{device_id}")
    def revoke_browser_capture_device(
        device_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = session.scalar(
                select(AuthToken).where(
                    AuthToken.id == device_id,
                    AuthToken.org_id == ctx.org_id,
                    AuthToken.user_id == ctx.user_id,
                    AuthToken.kind == "api_key",
                    AuthToken.revoked_at.is_(None),
                )
            )
            if row is None or set(row.scopes or ()) != {"capture:write"}:
                raise HTTPException(404, "Browser Capture device not found")
            row.revoked_at = datetime.now(UTC)
            return {"id": row.id, "revoked": True}

    return router

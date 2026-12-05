"""Identity service: two factor routes (5 operations under /auth)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_session
from sixsentences_server.api.shared.http import _throttle
from sixsentences_server.core.auth import (
    AuthContext,
    MFAError,
    disable_totp,
    enable_totp,
    regenerate_recovery_codes,
    start_totp_setup,
)
from sixsentences_server.core.db import User, db_session


class TwoFactorSetupRequest(BaseModel):
    password: str = Field(max_length=200)


class TwoFactorCodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=32)


class TwoFactorManageRequest(BaseModel):
    password: str = Field(max_length=200)
    code: str = Field(min_length=1, max_length=32)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the two factor routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)
    _login_limiter = ctx.login_limiter

    @router.get("/auth/2fa")
    def two_factor_status(
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            user = session.get(User, ctx.user_id)
            if user is None:
                raise HTTPException(404, "user not found")
            return {
                "enabled": user.two_factor_enabled_at is not None,
                "recovery_codes_remaining": len(user.two_factor_recovery_hashes or []),
            }

    @router.post("/auth/2fa/setup")
    def setup_two_factor(
        body: TwoFactorSetupRequest,
        request: Request,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Start an authenticator-app setup after password re-authentication."""
        _throttle(_login_limiter, request)
        with db_session() as session:
            try:
                secret, uri = start_totp_setup(session, ctx.user_id, body.password)
            except MFAError as exc:
                raise HTTPException(400, str(exc)) from exc
            return {"secret": secret, "otpauth_uri": uri, "issuer": "SixSentences_"}

    @router.post("/auth/2fa/enable")
    def confirm_two_factor(
        body: TwoFactorCodeRequest,
        request: Request,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        _throttle(_login_limiter, request)
        with db_session() as session:
            try:
                recovery_codes = enable_totp(
                    session, ctx.user_id, body.code, keep_token_id=ctx.token_id
                )
            except MFAError as exc:
                raise HTTPException(400, str(exc)) from exc
            return {"enabled": True, "recovery_codes": recovery_codes}

    @router.post("/auth/2fa/disable")
    def remove_two_factor(
        body: TwoFactorManageRequest,
        request: Request,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        _throttle(_login_limiter, request)
        with db_session() as session:
            try:
                disable_totp(
                    session,
                    ctx.user_id,
                    body.password,
                    body.code,
                    keep_token_id=ctx.token_id,
                )
            except MFAError as exc:
                raise HTTPException(400, str(exc)) from exc
            return {"enabled": False}

    @router.post("/auth/2fa/recovery-codes")
    def replace_two_factor_recovery_codes(
        body: TwoFactorManageRequest,
        request: Request,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        _throttle(_login_limiter, request)
        with db_session() as session:
            try:
                recovery_codes = regenerate_recovery_codes(
                    session, ctx.user_id, body.password, body.code
                )
            except MFAError as exc:
                raise HTTPException(400, str(exc)) from exc
            return {"recovery_codes": recovery_codes}

    return router

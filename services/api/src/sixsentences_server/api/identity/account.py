"""Identity service: account routes (8 operations under /auth)."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.http import _throttle
from sixsentences_server.config import get_settings
from sixsentences_server.core.assistant_preferences import normalize_assistant_preferences
from sixsentences_server.core.auth import AuthContext, AuthError, change_password
from sixsentences_server.core.db import User, db_session
from sixsentences_server.core.legal import (
    CURRENT_DPA_VERSION,
    CURRENT_PRIVACY_VERSION,
    CURRENT_TERMS_VERSION,
    latest_confirmed_controller_name,
    legal_reaccept_required,
    legal_requirements,
    record_age_confirmation,
    record_contract_acceptance,
    record_privacy_notice,
)
from sixsentences_server.core.pinboard import (
    PinboardConflictError,
    PinboardState,
    read_pinboard,
    write_pinboard,
)


class LegalReacceptanceRequest(BaseModel):
    age_requirement_confirmed: bool = False
    terms_accepted: bool = False
    terms_version: str = Field(default="", max_length=32)
    privacy_acknowledged: bool = False
    privacy_version: str = Field(default="", max_length=32)
    dpa_accepted: bool = False
    dpa_version: str = Field(default="", max_length=32)
    controller_name: str = Field(default="", max_length=240)
    controller_authority_confirmed: bool = False


class PrivacyNoticeRequest(BaseModel):
    privacy_version: str = Field(max_length=32)


class AssistantPreferencesRequest(BaseModel):
    detail: str = Field(pattern="^(concise|balanced|thorough)$")
    tone: str = Field(pattern="^(direct|academic|explanatory|critical)$")
    format: str = Field(pattern="^(adaptive|prose|structured)$")
    custom_instructions: str = Field(default="", max_length=800)


class AccountPreferences(BaseModel):
    language: str | None = Field(default=None, pattern="^(en|de)$")
    assistant_preferences: AssistantPreferencesRequest | None = None


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=200)
    new_password: str = Field(max_length=200)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the account routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)
    _login_limiter = ctx.login_limiter

    @router.post("/auth/password")
    def change_account_password(
        body: PasswordChange,
        request: Request,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Change the password of the signed-in user. Requires the current
        password; every OTHER session is signed out, this one stays."""
        _throttle(_login_limiter, request)
        with db_session() as session:
            try:
                change_password(
                    session,
                    ctx.user_id,
                    body.current_password,
                    body.new_password,
                    keep_token_id=ctx.token_id,
                )
            except AuthError as exc:
                raise HTTPException(400, str(exc)) from exc
        return {"note": "password updated; other sessions were signed out"}

    @router.post("/auth/legal-acceptance")
    def accept_current_legal_terms(
        body: LegalReacceptanceRequest, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Record an existing account's affirmative acceptance of a new legal version."""
        accepted_at = datetime.now(UTC)
        with db_session() as session:
            user = session.scalar(select(User).where(User.id == ctx.user_id).with_for_update())
            if user is None or not user.is_active:
                raise HTTPException(404, "user not found")
            required = legal_requirements(user)
            if required["age"] and (not body.age_requirement_confirmed):
                raise HTTPException(400, "Confirm that you are at least 18 years old.")
            if required["terms"] and (
                not body.terms_accepted or body.terms_version != CURRENT_TERMS_VERSION
            ):
                raise HTTPException(400, "Accept the current Terms.")
            if body.dpa_accepted and user.role != "owner":
                raise HTTPException(403, "Only an authorized workspace owner can conclude its DPA.")
            if (
                required["dpa"]
                and user.role == "owner"
                and (
                    not body.dpa_accepted
                    or body.dpa_version != CURRENT_DPA_VERSION
                    or (not body.controller_authority_confirmed)
                    or (len(body.controller_name.strip()) < 2)
                )
            ):
                raise HTTPException(
                    400,
                    "Name the controller, confirm your authority and accept the current DPA.",
                )
            if body.privacy_version and body.privacy_version != CURRENT_PRIVACY_VERSION:
                raise HTTPException(400, "Open the current Privacy Notice.")
            if required["age"]:
                record_age_confirmation(user, timestamp=accepted_at)
            if required["terms"]:
                record_contract_acceptance(user, "terms", timestamp=accepted_at)
                user.terms_version = CURRENT_TERMS_VERSION
                user.terms_accepted_at = accepted_at
            if required["dpa"] and user.role == "owner":
                record_contract_acceptance(
                    user,
                    "dpa",
                    controller_name=body.controller_name.strip(),
                    timestamp=accepted_at,
                )
                user.dpa_version = CURRENT_DPA_VERSION
                user.dpa_accepted_at = accepted_at
            if body.privacy_version == CURRENT_PRIVACY_VERSION:
                record_privacy_notice(user, timestamp=accepted_at)
            return {
                "terms_version": user.terms_version,
                "privacy_version": user.privacy_version,
                "dpa_version": user.dpa_version,
                "accepted_at": accepted_at.isoformat(),
            }

    @router.post("/auth/privacy-notice")
    def record_presented_privacy_notice(
        body: PrivacyNoticeRequest, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, str]:
        """Acknowledge presentation only, with no new contract or processing consent."""
        if body.privacy_version != CURRENT_PRIVACY_VERSION:
            raise HTTPException(400, "Open the current Privacy Notice.")
        with db_session() as session:
            user = session.scalar(select(User).where(User.id == ctx.user_id).with_for_update())
            if user is None:
                raise HTTPException(404, "user not found")
            record_privacy_notice(user)
        return {"privacy_version": CURRENT_PRIVACY_VERSION}

    @router.get("/auth/me")
    def whoami(ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            user = session.get(User, ctx.user_id)
            if user is None:
                raise HTTPException(404, "user not found")
            terms_version = user.terms_version
            privacy_version = user.privacy_version
            dpa_version = user.dpa_version
            legal_controller_name = latest_confirmed_controller_name(user)
            required = legal_requirements(user)
            reaccept_required = bool(
                get_settings().enforce_legal_acceptance and legal_reaccept_required(user)
            )
        return {
            "user_id": ctx.user_id,
            "email": ctx.email,
            "org_id": ctx.org_id,
            "role": ctx.role,
            "first_name": ctx.first_name,
            "language": ctx.language,
            "assistant_preferences": ctx.assistant_preferences,
            "onboarded": ctx.onboarded,
            "two_factor_enabled": ctx.two_factor_enabled,
            "terms_version": terms_version,
            "privacy_version": privacy_version,
            "dpa_version": dpa_version,
            "current_terms_version": CURRENT_TERMS_VERSION,
            "current_privacy_version": CURRENT_PRIVACY_VERSION,
            "current_dpa_version": CURRENT_DPA_VERSION,
            "legal_reaccept_required": reaccept_required,
            "legal_requirements": required,
            "legal_controller_name": legal_controller_name,
            "privacy_notice_update_available": required["privacy"],
        }

    @router.patch("/auth/preferences")
    def update_account_preferences(
        body: AccountPreferences, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Persist personal interface and assistant preferences."""
        with db_session() as session:
            user = session.get(User, ctx.user_id)
            if user is None:
                raise HTTPException(404, "user not found")
            if body.language is not None:
                user.language = body.language
            if body.assistant_preferences is not None:
                user.assistant_preferences = normalize_assistant_preferences(
                    body.assistant_preferences.model_dump()
                )
            return {
                "language": user.language,
                "assistant_preferences": normalize_assistant_preferences(
                    user.assistant_preferences
                ),
            }

    @router.get("/auth/pinboard", response_model=PinboardState)
    def get_personal_pinboard(
        response: Response,
        ctx: AuthContext = Depends(require_session),
    ) -> PinboardState:
        """Retrieve personal notes; workspace ownership grants no access to others."""
        response.headers["Cache-Control"] = "no-store"
        with db_session() as session:
            return read_pinboard(session, user_id=ctx.user_id, org_id=ctx.org_id)

    @router.put("/auth/pinboard", response_model=PinboardState)
    def save_personal_pinboard(
        body: PinboardState,
        response: Response,
        ctx: AuthContext = Depends(require_session),
    ) -> PinboardState:
        """Save a revision-bound personal desk without invoking any AI provider."""
        response.headers["Cache-Control"] = "no-store"
        with db_session() as session:
            try:
                return write_pinboard(session, user_id=ctx.user_id, org_id=ctx.org_id, state=body)
            except PinboardConflictError as exc:
                raise HTTPException(
                    409,
                    {
                        "code": "pinboard_conflict",
                        "message": "Reload the current desk before saving.",
                    },
                    headers={"Cache-Control": "no-store"},
                ) from exc

    @router.post("/auth/onboarded")
    def mark_onboarded(ctx: AuthContext = Depends(require_session)) -> dict[str, Any]:
        """Mark the first-run intro finished (or skipped). Idempotent: the
        first call stamps the time, later calls leave it unchanged, so the
        welcome overlay shows exactly once."""
        with db_session() as session:
            user = session.get(User, ctx.user_id)
            if user is None:
                raise HTTPException(404, "user not found")
            if user.onboarded_at is None:
                user.onboarded_at = datetime.now(UTC)
            return {"onboarded": True}

    return router

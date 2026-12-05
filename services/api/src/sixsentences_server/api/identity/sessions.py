"""Identity service: sessions routes (12 operations under /auth)."""

import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_session
from sixsentences_server.api.shared.http import _throttle
from sixsentences_server.config import Settings, get_settings
from sixsentences_server.core.auth import (
    SIGNUP_PASSWORD_MIN_LENGTH,
    AuthContext,
    AuthError,
    EmailVerificationRequired,
    GoogleAccountLinkRequired,
    MFAError,
    MFARequired,
    SetupAlreadyCompletedError,
    authenticate,
    authenticate_google,
    complete_first_run_setup,
    create_email_verification_token,
    create_mfa_challenge,
    create_reset_token,
    needs_first_run_setup,
    provision_owner,
    register,
    reset_password,
    revoke_token,
    validate_signup_password,
    verify_email,
    verify_mfa_challenge,
)
from sixsentences_server.core.db import User, db_session
from sixsentences_server.core.google_auth import GoogleTokenError, verify_google_id_token
from sixsentences_server.core.legal import (
    LegalAcceptanceError,
    record_signup_acceptance,
    validate_signup_acceptance,
)
from sixsentences_server.mail import (
    MailDeliveryError,
    RenderedEmail,
    password_reset_email,
    send_email,
    signup_verification_email,
)


def _send_email_best_effort(recipient: str, rendered: RenderedEmail, settings: Settings) -> None:
    """Deliver an account email after the HTTP response without leaking state."""
    try:
        send_email(recipient, rendered, settings=settings)
    except MailDeliveryError:
        logging.getLogger(__name__).exception("account email delivery failed")


class RegisterRequest(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(min_length=SIGNUP_PASSWORD_MIN_LENGTH, max_length=200)
    org_name: str = Field(default="", max_length=200)
    name: str = Field(min_length=1, max_length=80)
    age_requirement_confirmed: bool = False
    terms_accepted: bool = False
    terms_version: str = Field(default="", max_length=32)
    privacy_acknowledged: bool = False
    privacy_version: str = Field(default="", max_length=32)
    dpa_accepted: bool = False
    dpa_version: str = Field(default="", max_length=32)
    marketing_consent: bool = False


class LoginRequest(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=200)


class FirstRunSetupRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    password: str = Field(min_length=SIGNUP_PASSWORD_MIN_LENGTH, max_length=200)
    name: str = Field(min_length=1, max_length=80)
    org_name: str = Field(default="", max_length=200)


class GoogleAuthRequest(BaseModel):
    credential: str = Field(min_length=100, max_length=8192)
    intent: str = Field(pattern="^(login|signup)$")
    org_name: str = Field(default="", max_length=200)
    age_requirement_confirmed: bool = False
    terms_accepted: bool = False
    terms_version: str = Field(default="", max_length=32)
    privacy_acknowledged: bool = False
    privacy_version: str = Field(default="", max_length=32)
    dpa_accepted: bool = False
    dpa_version: str = Field(default="", max_length=32)
    marketing_consent: bool = False


class MFAChallengeRequest(BaseModel):
    challenge: str = Field(min_length=20, max_length=200)
    code: str = Field(min_length=1, max_length=32)


class ForgotRequest(BaseModel):
    email: str = Field(max_length=320)


class ResetRequest(BaseModel):
    token: str = Field(max_length=200)
    password: str = Field(min_length=8, max_length=200)


class EmailTokenRequest(BaseModel):
    token: str = Field(min_length=20, max_length=200)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the sessions routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)
    _auth_mail_limiter = ctx.auth_mail_limiter
    _auth_token_limiter = ctx.auth_token_limiter
    _login_limiter = ctx.login_limiter
    _signup_limiter = ctx.signup_limiter

    @router.get("/auth/signup-status")
    def signup_status(response: Response) -> dict[str, bool]:
        """Tell the sign-in page whether public registration is open."""
        response.headers["Cache-Control"] = "no-store"
        return {"enabled": get_settings().self_signup}

    @router.get("/auth/setup")
    def first_run_setup_status(response: Response) -> dict[str, bool]:
        """Report whether this deployment still needs its first account."""
        response.headers["Cache-Control"] = "no-store"
        with db_session() as session:
            required = needs_first_run_setup(session)
        return {
            "required": required,
            "available": required and get_settings().deployment_mode == "local",
        }

    @router.post("/auth/setup", status_code=201)
    def complete_setup(body: FirstRunSetupRequest, request: Request) -> dict[str, Any]:
        """Create the first owner of a local workspace and sign it in."""
        _throttle(_signup_limiter, request)
        if get_settings().deployment_mode != "local":
            raise HTTPException(
                403,
                "Browser setup is only available for local workspaces. Create the first "
                "owner on the server with 'six-community auth create-owner'.",
            )
        try:
            validate_signup_password(body.password, email=body.email, first_name=body.name)
        except AuthError as exc:
            raise HTTPException(400, str(exc)) from exc
        with db_session() as session:
            try:
                user, token = complete_first_run_setup(
                    session, body.email, body.password, body.org_name, body.name
                )
            except SetupAlreadyCompletedError as exc:
                raise HTTPException(
                    409, "This workspace is already set up. Sign in instead."
                ) from exc
            except AuthError as exc:
                raise HTTPException(400, str(exc)) from exc
            return {
                "token": token,
                "user": {"id": user.id, "email": user.email, "role": user.role},
                "org_id": user.org_id,
            }

    @router.post("/auth/register", status_code=201)
    def register_account(
        body: RegisterRequest, request: Request, background: BackgroundTasks
    ) -> dict[str, Any]:
        settings = get_settings()
        if not settings.self_signup:
            raise HTTPException(403, "Registration is disabled by this deployment.")
        _throttle(_signup_limiter, request)
        if settings.enforce_legal_acceptance:
            try:
                validate_signup_acceptance(
                    age_requirement_confirmed=body.age_requirement_confirmed,
                    terms_accepted=body.terms_accepted,
                    terms_version=body.terms_version,
                    privacy_acknowledged=body.privacy_acknowledged,
                    privacy_version=body.privacy_version,
                    dpa_accepted=body.dpa_accepted,
                    dpa_version=body.dpa_version,
                )
            except LegalAcceptanceError as exc:
                raise HTTPException(400, str(exc)) from exc
        try:
            validate_signup_password(body.password, email=body.email, first_name=body.name)
        except AuthError as exc:
            raise HTTPException(400, str(exc)) from exc
        if settings.require_email_verification:
            normalized_email = body.email.strip().lower()
            delivery: tuple[str, str, str, int] | None = None
            with db_session() as session:
                user = session.scalar(select(User).where(User.email == normalized_email))
                created_user = user is None
                if user is None:
                    try:
                        user = provision_owner(
                            session,
                            normalized_email,
                            body.password,
                            body.org_name,
                            body.name,
                            email_verified=False,
                        )
                    except AuthError as exc:
                        if str(exc) != "email already registered":
                            raise HTTPException(400, str(exc)) from exc
                        created_user = False
                        user = session.scalar(select(User).where(User.email == normalized_email))
                    if created_user and user is not None and settings.enforce_legal_acceptance:
                        record_signup_acceptance(
                            user,
                            terms_version=body.terms_version,
                            privacy_version=body.privacy_version,
                            dpa_version=body.dpa_version,
                            marketing_consent=body.marketing_consent,
                        )
                if (
                    created_user
                    and user is not None
                    and (user.email_verified_at is None)
                    and user.is_active
                ):
                    raw_token = create_email_verification_token(session, user)
                    if raw_token is not None:
                        delivery = (user.email, user.first_name, raw_token, user.id)
            if delivery is not None:
                email, first_name, raw_token, _user_id = delivery
                background.add_task(
                    _send_email_best_effort,
                    email,
                    signup_verification_email(
                        first_name=first_name,
                        verify_url=f"{settings.app_url}/verify?token={raw_token}",
                    ),
                    settings,
                )
            return {
                "verification_required": True,
                "email_sent": True,
                "email": normalized_email,
            }
        with db_session() as session:
            try:
                user, token = register(session, body.email, body.password, body.org_name, body.name)
            except AuthError as exc:
                raise HTTPException(400, str(exc)) from exc
            if settings.enforce_legal_acceptance:
                record_signup_acceptance(
                    user,
                    terms_version=body.terms_version,
                    privacy_version=body.privacy_version,
                    dpa_version=body.dpa_version,
                    marketing_consent=body.marketing_consent,
                )
            return {
                "token": token,
                "verification_required": False,
                "user": {"id": user.id, "email": user.email, "role": user.role},
                "org_id": user.org_id,
            }

    @router.post("/auth/login")
    def login(body: LoginRequest, request: Request) -> dict[str, Any]:
        _throttle(_login_limiter, request)
        with db_session() as session:
            try:
                token = authenticate(session, body.email, body.password)
            except MFARequired as exc:
                challenge = create_mfa_challenge(session, exc.user_id)
                return {
                    "mfa_required": True,
                    "challenge": challenge,
                    "expires_in_seconds": 300,
                }
            except EmailVerificationRequired as exc:
                raise HTTPException(401, "invalid credentials") from exc
            except AuthError as exc:
                raise HTTPException(401, "invalid credentials") from exc
            return {"token": token}

    @router.post("/auth/google")
    def google_authentication(body: GoogleAuthRequest, request: Request) -> dict[str, Any]:
        """Exchange a verified Google identity credential for a local session."""
        settings = get_settings()
        if not settings.google_oauth_client_id:
            raise HTTPException(503, "Google sign-in is not configured.")
        if body.intent == "signup" and (not settings.self_signup):
            raise HTTPException(403, "Registration is currently paused. Please check back soon.")
        if body.intent == "signup" and settings.enforce_legal_acceptance:
            try:
                validate_signup_acceptance(
                    age_requirement_confirmed=body.age_requirement_confirmed,
                    terms_accepted=body.terms_accepted,
                    terms_version=body.terms_version,
                    privacy_acknowledged=body.privacy_acknowledged,
                    privacy_version=body.privacy_version,
                    dpa_accepted=body.dpa_accepted,
                    dpa_version=body.dpa_version,
                )
            except LegalAcceptanceError as exc:
                raise HTTPException(400, str(exc)) from exc
        _throttle(_signup_limiter if body.intent == "signup" else _login_limiter, request)
        try:
            identity = verify_google_id_token(body.credential, settings.google_oauth_client_id)
        except GoogleTokenError as exc:
            logging.getLogger(__name__).info("Google credential rejected: %s", exc)
            raise HTTPException(
                401, "Google could not verify this sign-in. Please try again."
            ) from exc
        verification: tuple[str, str, str, int] | None = None
        with db_session() as session:
            try:
                result = authenticate_google(
                    session,
                    identity,
                    intent=body.intent,
                    allow_signup=settings.self_signup,
                    org_name=body.org_name,
                )
            except MFARequired as exc:
                challenge = create_mfa_challenge(session, exc.user_id)
                return {
                    "mfa_required": True,
                    "challenge": challenge,
                    "expires_in_seconds": 300,
                }
            except GoogleAccountLinkRequired as exc:
                raise HTTPException(409, str(exc)) from exc
            except EmailVerificationRequired as exc:
                raise HTTPException(403, "Confirm your email before signing in.") from exc
            except AuthError as exc:
                status = 400 if body.intent == "signup" else 401
                message = (
                    str(exc)
                    if body.intent == "signup"
                    else "No SixSentences_ account is linked to this Google account."
                )
                raise HTTPException(status, message) from exc
            if result.created and settings.enforce_legal_acceptance:
                record_signup_acceptance(
                    result.user,
                    terms_version=body.terms_version,
                    privacy_version=body.privacy_version,
                    dpa_version=body.dpa_version,
                    marketing_consent=body.marketing_consent,
                )
            if result.verification_required:
                raw_token = create_email_verification_token(session, result.user)
                assert raw_token is not None
                verification = (
                    result.user.email,
                    result.user.first_name,
                    raw_token,
                    result.user.org_id,
                )
            else:
                assert result.token is not None
                return {
                    "token": result.token,
                    "verification_required": False,
                    "user": {
                        "id": result.user.id,
                        "email": result.user.email,
                        "role": result.user.role,
                    },
                    "org_id": result.user.org_id,
                }
        assert verification is not None
        email, first_name, raw_token, org_id = verification
        email_sent = True
        try:
            send_email(
                email,
                signup_verification_email(
                    first_name=first_name,
                    verify_url=f"{settings.app_url}/verify?token={raw_token}",
                ),
                settings=settings,
            )
        except MailDeliveryError:
            email_sent = False
            logging.getLogger(__name__).exception(
                "Google signup verification email failed for %s", email
            )
        return {
            "verification_required": True,
            "email_sent": email_sent,
            "email": email,
            "org_id": org_id,
        }

    @router.post("/auth/2fa/verify")
    def verify_two_factor_login(body: MFAChallengeRequest, request: Request) -> dict[str, Any]:
        """Spend the short-lived password challenge with TOTP or recovery code."""
        _throttle(_login_limiter, request)
        with db_session() as session:
            try:
                token = verify_mfa_challenge(session, body.challenge, body.code)
            except MFAError as exc:
                raise HTTPException(
                    401, "Invalid, expired, or already used authentication code."
                ) from exc
            return {"token": token}

    @router.post("/auth/verify")
    def verify_account_email(body: EmailTokenRequest, request: Request) -> dict[str, Any]:
        _throttle(_auth_token_limiter, request)
        with db_session() as session:
            verified = verify_email(session, body.token)
            if verified is None:
                raise HTTPException(400, "invalid or expired verification token")
            user, token = verified
            return {"token": token, "email": user.email, "org_id": user.org_id}

    @router.post("/auth/verification/resend")
    def resend_account_verification(
        body: ForgotRequest, request: Request, background: BackgroundTasks
    ) -> dict[str, Any]:
        _throttle(_auth_mail_limiter, request)
        email = body.email.strip().lower()
        raw_token: str | None = None
        first_name = ""
        with db_session() as session:
            user = session.scalar(select(User).where(User.email == email))
            if user is not None:
                raw_token = create_email_verification_token(session, user)
                first_name = user.first_name
        if raw_token:
            settings = get_settings()
            background.add_task(
                _send_email_best_effort,
                email,
                signup_verification_email(
                    first_name=first_name,
                    verify_url=f"{settings.app_url}/verify?token={raw_token}",
                ),
                settings,
            )
        return {"note": "If the account is waiting for confirmation, a new email was sent."}

    @router.post("/auth/forgot")
    def forgot_password(
        body: ForgotRequest, request: Request, background: BackgroundTasks
    ) -> dict[str, Any]:
        """Issue and email a one-hour reset token without account disclosure."""
        _throttle(_auth_mail_limiter, request)
        with db_session() as session:
            raw = create_reset_token(session, body.email)
        if raw:
            settings = get_settings()
            background.add_task(
                _send_email_best_effort,
                body.email.strip().lower(),
                password_reset_email(reset_url=f"{settings.app_url}/reset?token={raw}"),
                settings,
            )
        return {"note": "if the account exists, password reset instructions were sent"}

    @router.post("/auth/reset")
    def reset_account_password(body: ResetRequest, request: Request) -> dict[str, Any]:
        _throttle(_auth_token_limiter, request)
        with db_session() as session:
            try:
                ok = reset_password(session, body.token, body.password)
            except AuthError as exc:
                raise HTTPException(400, str(exc)) from exc
        if not ok:
            raise HTTPException(400, "invalid or expired reset token")
        return {"note": "password updated; every existing session was signed out"}

    @router.post("/auth/logout")
    def logout(ctx: AuthContext = Depends(require_session)) -> dict[str, bool]:
        """Revoke the current interactive session, including during reacceptance."""
        with db_session() as session:
            if not revoke_token(session, ctx.org_id, ctx.token_id):
                raise HTTPException(401, "invalid or expired token")
        return {"logged_out": True}

    return router

"""Auth helpers used by several services; they become service APIs once databases separate."""

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from sixsentences_server.api.shared.entitlements import _http_402
from sixsentences_server.api.shared.http import _rate_limit_allowed
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext, api_key_scope_for, resolve_token
from sixsentences_server.core.db import Org, User, db_session
from sixsentences_server.core.entitlements import EntitlementError, check_feature
from sixsentences_server.core.legal import (
    CURRENT_DPA_VERSION,
    CURRENT_PRIVACY_VERSION,
    CURRENT_TERMS_VERSION,
    legal_reaccept_required,
)
from sixsentences_server.core.ratelimit import build_rate_limiter

_security = HTTPBearer(auto_error=False)


_api_key_limiter = build_rate_limiter("api-key", max_hits=120, window_seconds=60.0)


_browser_capture_org_limiter = build_rate_limiter(
    "browser-capture-org", max_hits=120, window_seconds=60.0
)


def _enforce_api_key_access(ctx: AuthContext, method: str, route_path: str) -> None:
    """Deny machine credentials everywhere except the explicit public API.

    This is intentionally independent from tenant checks. A key must pass both
    function-level authorization here and the existing object/org ownership
    checks inside each endpoint.
    """
    if ctx.token_kind != "api_key":
        return
    required_scope = api_key_scope_for(method, route_path)
    if required_scope is None:
        raise HTTPException(
            403,
            {
                "code": "api_key_endpoint_forbidden",
                "message": "This endpoint requires an interactive session.",
            },
        )
    if required_scope not in ctx.api_scopes:
        raise HTTPException(
            403,
            {
                "code": "insufficient_scope",
                "message": f"This endpoint requires the {required_scope} scope.",
                "required_scope": required_scope,
                "granted_scopes": list(ctx.api_scopes),
            },
        )
    if not _rate_limit_allowed(_api_key_limiter, str(ctx.token_id)):
        raise HTTPException(
            429,
            {
                "code": "api_key_rate_limited",
                "message": "This API key exceeded 120 requests per minute.",
            },
            headers={"Retry-After": "60"},
        )


def _check_api_key_scope(ctx: AuthContext, method: str, route_path: str) -> str | None:
    """Check endpoint/scope without consuming the request rate-limit slot."""
    if ctx.token_kind != "api_key":
        return None
    required_scope = api_key_scope_for(method, route_path)
    if required_scope is None:
        raise HTTPException(
            403,
            {
                "code": "api_key_endpoint_forbidden",
                "message": "This endpoint requires an interactive session.",
            },
        )
    if required_scope not in ctx.api_scopes:
        raise HTTPException(
            403,
            {
                "code": "insufficient_scope",
                "message": f"This endpoint requires the {required_scope} scope.",
                "required_scope": required_scope,
                "granted_scopes": list(ctx.api_scopes),
            },
        )
    return required_scope


_LEGAL_REACCEPT_EXEMPT_OPERATIONS = frozenset(
    {
        ("GET", "/auth/me"),
        ("POST", "/auth/legal-acceptance"),
        ("POST", "/auth/privacy-notice"),
        ("POST", "/auth/logout"),
        ("POST", "/auth/account/export"),
        ("DELETE", "/auth/account"),
        ("POST", "/auth/password"),
        ("GET", "/auth/2fa"),
        ("POST", "/auth/2fa/setup"),
        ("POST", "/auth/2fa/enable"),
        ("POST", "/auth/2fa/disable"),
        ("POST", "/auth/2fa/recovery-codes"),
        ("PATCH", "/auth/preferences"),
        ("GET", "/auth/api-keys"),
        ("GET", "/auth/api-key-scopes"),
        ("DELETE", "/auth/api-keys/{token_id}"),
    }
)


def _enforce_current_user_legal_acceptance(user: User, method: str, route_path: str) -> None:
    """Preserve account rights without opening new purchases or product writes.

    The narrow exception list preserves the user's ability to inspect the
    requirement, accept it, sign out, export their data or delete the account.
    Existing API-key scope and session-only rules still run independently.
    """
    if (
        not get_settings().enforce_legal_acceptance
        or (method.upper(), route_path) in _LEGAL_REACCEPT_EXEMPT_OPERATIONS
        or (not legal_reaccept_required(user))
    ):
        return
    raise HTTPException(
        428,
        {
            "code": "legal_reaccept_required",
            "message": "Accept the current legal documents before using the product.",
            "current_terms_version": CURRENT_TERMS_VERSION,
            "current_privacy_version": CURRENT_PRIVACY_VERSION,
            "current_dpa_version": CURRENT_DPA_VERSION,
        },
    )


def require_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_security),
) -> AuthContext:
    if credentials is None:
        raise HTTPException(401, "authentication required")
    route = request.scope.get("route")
    route_path = str(getattr(route, "path", request.url.path))
    required_scope: str | None = None
    org: Org | None = None
    with db_session() as session:
        ctx = resolve_token(session, credentials.credentials)
        if ctx is not None and ctx.token_kind == "api_key":
            org = session.get(Org, ctx.org_id)
            if org is None:
                raise HTTPException(401, "invalid or expired token")
            required_scope = _check_api_key_scope(ctx, request.method, route_path)
        if ctx is not None:
            user = session.get(User, ctx.user_id)
            if user is None:
                raise HTTPException(401, "invalid or expired token")
            _enforce_current_user_legal_acceptance(user, request.method, route_path)
        if ctx is not None and ctx.token_kind == "api_key":
            assert org is not None
            product_route = (required_scope or "").startswith(("companion:", "capture:"))
            if not product_route:
                try:
                    check_feature(org, "api_access")
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
    if ctx is None:
        raise HTTPException(401, "invalid or expired token")
    _enforce_api_key_access(ctx, request.method, route_path)
    required_scope = api_key_scope_for(request.method, route_path)
    if (
        ctx.token_kind == "api_key"
        and (required_scope or "").startswith("capture:")
        and (not _rate_limit_allowed(_browser_capture_org_limiter, str(ctx.org_id)))
    ):
        raise HTTPException(
            429,
            {
                "code": "browser_capture_rate_limited",
                "message": "This workspace exceeded 120 Browser Capture requests per minute.",
            },
            headers={"Retry-After": "60"},
        )
    return ctx


def require_session(ctx: AuthContext = Depends(require_auth)) -> AuthContext:
    """Account administration needs an interactive sign-in, never an API key.

    API keys are scoped to research (projects, runs, results, chat, exports);
    creating users and managing keys or webhooks stay with a
    human session so a leaked key cannot take over the workspace.
    """
    if ctx.token_kind != "session":
        raise HTTPException(403, "API keys cannot manage the account; sign in instead")
    return ctx


def require_owner(ctx: AuthContext = Depends(require_session)) -> AuthContext:
    if ctx.role != "owner":
        raise HTTPException(403, "owner role required")
    return ctx

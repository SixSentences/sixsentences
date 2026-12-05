"""Per-application state handed to every route factory."""

from dataclasses import dataclass

from fastapi import FastAPI

from sixsentences_server.core.ratelimit import RateLimiterLike, build_rate_limiter


@dataclass(frozen=True)
class AppContext:
    """The application a router serves and the rate limiters it owns.

    Routes keep the application as their dependency-override provider, so
    ``app.dependency_overrides`` applies to them like to routes declared on
    the application itself.
    """

    app: FastAPI
    login_limiter: RateLimiterLike
    signup_limiter: RateLimiterLike
    auth_token_limiter: RateLimiterLike
    auth_mail_limiter: RateLimiterLike
    public_read_limiter: RateLimiterLike
    legal_action_limiter: RateLimiterLike
    survey_response_limiter: RateLimiterLike
    talk_limiter: RateLimiterLike


def build_context(app: FastAPI) -> AppContext:
    """Create fresh limiters, so every application counts on its own."""
    return AppContext(
        app=app,
        login_limiter=build_rate_limiter("auth-login", max_hits=10, window_seconds=60.0),
        signup_limiter=build_rate_limiter("auth-signup", max_hits=5, window_seconds=60.0),
        auth_token_limiter=build_rate_limiter("auth-token", max_hits=10, window_seconds=60.0),
        auth_mail_limiter=build_rate_limiter("auth-mail", max_hits=5, window_seconds=60.0),
        public_read_limiter=build_rate_limiter("public-read", max_hits=120, window_seconds=60.0),
        legal_action_limiter=build_rate_limiter("legal-action", max_hits=30, window_seconds=3600.0),
        survey_response_limiter=build_rate_limiter(
            "survey-response", max_hits=30, window_seconds=60.0
        ),
        talk_limiter=build_rate_limiter("talk", max_hits=10, window_seconds=60.0),
    )

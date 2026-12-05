"""Http helpers used by several services; they become service APIs once databases separate."""

import logging

from fastapi import HTTPException, Request

from sixsentences_server.core.ratelimit import RateLimiterLike, RateLimiterUnavailable


def _log_identifier(value: str) -> str:
    """Keep a caller-supplied identifier on the log line it belongs to.

    A path parameter is caller-controlled text: a newline in it would let the
    caller forge a second, fully-formed log record, which is how an audit trail
    stops being evidence. Line breaks become spaces and the value is truncated.
    """
    return value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")[:200]


def _rate_limit_allowed(limiter: RateLimiterLike, key: str) -> bool:
    """Return a limiter decision without ever failing open."""
    try:
        return limiter.allow(key)
    except RateLimiterUnavailable as exc:
        logging.getLogger(__name__).error("Shared rate limiter unavailable")
        raise HTTPException(
            503,
            {
                "code": "rate_limit_unavailable",
                "message": "This action is temporarily unavailable. Please try again.",
            },
            headers={"Retry-After": "5"},
        ) from exc


def _last_sse_event_id(request: Request) -> int:
    """Parse a bounded replay cursor from the standard SSE request header."""
    raw = request.headers.get("last-event-id", "0").strip()
    if not raw.isdigit():
        return 0
    return min(int(raw), 2147483647)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def _throttle(limiter: RateLimiterLike, request: Request) -> None:
    if not _rate_limit_allowed(limiter, _client_ip(request)):
        retry_after = str(max(1, int(limiter.window_seconds)))
        raise HTTPException(
            429,
            "Too many attempts. Please wait and try again.",
            headers={"Retry-After": retry_after},
        )

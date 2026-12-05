"""Application shell shared by every service: logging, database, CORS and middleware."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

import sixsentences_server
from sixsentences_server.config import get_settings
from sixsentences_server.core.db import init_db
from sixsentences_server.core.limits import MAX_REQUEST_BODY_BYTES
from sixsentences_server.core.security_logging import install_sensitive_log_filter


def create_base_app() -> FastAPI:
    """Create an application with the shared middleware and no routes."""
    install_sensitive_log_filter()
    app = FastAPI(
        title="SixSentences_ API",
        version=sixsentences_server.__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    init_db()

    @app.exception_handler(RequestValidationError)
    async def _request_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Preserve FastAPI's 422 contract without reflecting request values.

        Pydantic includes the full containing object under ``input`` for some
        sibling-field failures. That object can contain write-only secrets such
        as a GitHub PAT even when the secret field itself parsed successfully.
        Never inspect or serialize ``exc.body`` here.
        """

        def without_inputs(value: Any) -> Any:
            if isinstance(value, Mapping):
                return {
                    key: without_inputs(item) for key, item in value.items() if str(key) != "input"
                }
            if isinstance(value, (list, tuple)):
                return [without_inputs(item) for item in value]
            return value

        errors = without_inputs(exc.errors())
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})

    origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials="*" not in origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.middleware("http")
    async def _security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response: Response
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                declared_bytes = int(content_length)
            except ValueError:
                response = JSONResponse(
                    status_code=400, content={"detail": "invalid Content-Length"}
                )
            else:
                if declared_bytes < 0:
                    response = JSONResponse(
                        status_code=400, content={"detail": "invalid Content-Length"}
                    )
                elif declared_bytes > MAX_REQUEST_BODY_BYTES:
                    response = JSONResponse(
                        status_code=413, content={"detail": "request body is too large"}
                    )
                else:
                    response = await call_next(request)
        else:
            response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive, nosnippet"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        )
        if "content-security-policy" not in response.headers:
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
            )
        if request.headers.get("authorization"):
            if "cache-control" not in response.headers:
                response.headers["Cache-Control"] = "private, no-store"
            vary = response.headers.get("Vary", "")
            vary_values = {value.strip() for value in vary.split(",") if value.strip()}
            vary_values.add("Authorization")
            response.headers["Vary"] = ", ".join(sorted(vary_values))
        return response

    return app

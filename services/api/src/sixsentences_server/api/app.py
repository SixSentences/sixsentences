"""The all-in-one FastAPI application.

Authentication is a bearer token in ``Authorization: Bearer <token>``: a session
token from sign-in or a scoped, expiring API key. Every tenant route is scoped to
the caller's org_id, and cross-tenant access returns 404 so existence is not
leaked. Only the sign-in, registration, recovery, setup and health routes and
explicitly configured participant routes are public.

The routes live in one package per service (``api/<service>``). This module
assembles all of them into one application; ``api/services.py`` builds the
application for a single service.
"""

from fastapi import FastAPI

from sixsentences_server.api.services import create_service_app


def create_app() -> FastAPI:
    """Create the all-in-one application that serves every service."""
    return create_service_app("all")


app = create_app()

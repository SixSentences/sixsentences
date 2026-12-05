"""Service registry: which route factories make up each deployable service."""

from collections.abc import Callable, Sequence

from fastapi import APIRouter, FastAPI

from sixsentences_server.api import (
    assistant,
    datahub,
    identity,
    library,
    platform,
    review,
    studies,
    writing,
)
from sixsentences_server.api.context import AppContext, build_context
from sixsentences_server.api.http import create_base_app

RouterFactory = Callable[[AppContext], APIRouter]
Installer = Callable[[FastAPI], None]

SERVICES: dict[str, tuple[Sequence[RouterFactory], Sequence[Installer]]] = {
    "identity": (identity.ROUTERS, identity.INSTALLERS),
    "library": (library.ROUTERS, library.INSTALLERS),
    "review": (review.ROUTERS, review.INSTALLERS),
    "assistant": (assistant.ROUTERS, assistant.INSTALLERS),
    "writing": (writing.ROUTERS, writing.INSTALLERS),
    "datahub": (datahub.ROUTERS, datahub.INSTALLERS),
    "studies": (studies.ROUTERS, studies.INSTALLERS),
    "platform": (platform.ROUTERS, platform.INSTALLERS),
}

# Route registration order of the original single application. Overlapping
# paths resolve to the first match, so the all-in-one app keeps this order.
ALL_IN_ONE_ORDER: tuple[RouterFactory, ...] = (
    platform.health.build_router,
    assistant.agent_turns.build_router,
    identity.sessions.build_router,
    identity.account.build_router,
    identity.two_factor.build_router,
    identity.devices.build_router,
    library.capture.build_router,
    identity.api_keys.build_router,
    platform.privacy.build_router,
    identity.members.build_router,
    assistant.models.build_router,
    review.runs.build_router,
    platform.usage.build_router,
    writing.templates.build_router,
    writing.documents.build_router,
    writing.edits.build_router,
    writing.collaboration.build_router,
    writing.sources.build_router,
    writing.compile.build_router,
    writing.public.build_router,
    writing.chat.build_router,
    datahub.analyses.build_router,
    studies.surveys.build_router,
    studies.public.build_router,
    datahub.datasets.build_router,
    datahub.repository_connections.build_router,
    datahub.repository_analyses.build_router,
    datahub.figures.build_router,
    studies.interviews.build_router,
    studies.voice.build_router,
    studies.voice_chat.build_router,
    library.imports.build_router,
    library.references.build_router,
    identity.webhooks.build_router,
    identity.projects.build_router,
    review.projects.build_router,
    review.evidence.build_router,
    review.control_room.build_router,
    review.protocol.build_router,
    review.screening.build_router,
    library.documents.build_router,
    library.run_documents.build_router,
    library.shares.build_router,
    library.citations.build_router,
    library.enrichments.build_router,
    library.annotations.build_router,
    library.translations.build_router,
    review.exports.build_router,
    library.web_sources.build_router,
    review.public.build_router,
    assistant.chat.build_router,
    assistant.companion.build_router,
    review.extraction.build_router,
    review.living.build_router,
    platform.openapi.build_router,
    assistant.mcp.build_router,
)


def create_service_app(name: str) -> FastAPI:
    """Create the application for one service, or for all of them with ``"all"``."""
    if name != "all" and name not in SERVICES:
        raise ValueError(f"unknown service: {name}")
    app = create_base_app()
    ctx = build_context(app)
    factories = ALL_IN_ONE_ORDER if name == "all" else SERVICES[name][0]
    for factory in factories:
        # Flat routes, as the route installers attach theirs: route-level checks
        # and the contract tooling read app.routes directly.
        app.router.routes.extend(factory(ctx).routes)
    selected = SERVICES.values() if name == "all" else (SERVICES[name],)
    for _routers, installers in selected:
        for install in installers:
            install(app)
    return app

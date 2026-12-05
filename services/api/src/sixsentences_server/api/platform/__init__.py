"""Platform service: health, usage estimates, public API contract and privacy."""

from sixsentences_server.api.platform import health, openapi, privacy, usage

ROUTERS = (
    health.build_router,
    privacy.build_router,
    usage.build_router,
    openapi.build_router,
)
INSTALLERS = ()

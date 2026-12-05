"""Review service: systematic review runs, protocols, screening and exports."""

from sixsentences_server.api.review import (
    control_room,
    evidence,
    exports,
    extraction,
    living,
    projects,
    protocol,
    public,
    runs,
    screening,
)

ROUTERS = (
    runs.build_router,
    projects.build_router,
    evidence.build_router,
    control_room.build_router,
    protocol.build_router,
    screening.build_router,
    exports.build_router,
    public.build_router,
    extraction.build_router,
    living.build_router,
)
INSTALLERS = ()

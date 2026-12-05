"""Identity service: accounts, sessions, API keys, members, webhooks and projects."""

from sixsentences_server.api.identity import (
    account,
    api_keys,
    devices,
    members,
    projects,
    sessions,
    two_factor,
    webhooks,
)

ROUTERS = (
    sessions.build_router,
    account.build_router,
    two_factor.build_router,
    devices.build_router,
    api_keys.build_router,
    members.build_router,
    webhooks.build_router,
    projects.build_router,
)
INSTALLERS = ()

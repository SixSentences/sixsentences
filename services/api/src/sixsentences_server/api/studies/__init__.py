"""Studies service: surveys, interviews, voice studies and participant routes."""

from sixsentences_server.api.studies import interviews, live, public, surveys, voice, voice_chat

ROUTERS = (
    surveys.build_router,
    public.build_router,
    interviews.build_router,
    voice.build_router,
    voice_chat.build_router,
)
INSTALLERS = (
    live.install_routes,
    voice.install_routes,
)

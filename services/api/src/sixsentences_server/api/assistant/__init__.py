"""Assistant service: run chat, agent turns, companion paper chats and models."""

from sixsentences_server.api.assistant import agent_turns, chat, companion, mcp, models

ROUTERS = (
    agent_turns.build_router,
    models.build_router,
    chat.build_router,
    companion.build_router,
    mcp.build_router,
)
INSTALLERS = ()

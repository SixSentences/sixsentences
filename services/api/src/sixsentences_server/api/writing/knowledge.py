"""Writing service: knowledge helpers."""

from fastapi import FastAPI

from sixsentences_server.api.shared.auth import require_session
from sixsentences_server.knowledge.workspace import install_knowledge_workspace_routes


def install_routes(app: FastAPI) -> None:
    """Install the routes this module registers on the application directly."""
    install_knowledge_workspace_routes(app, require_session=require_session)

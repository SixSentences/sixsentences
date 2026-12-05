"""Writing service: manuscripts, templates, sources, compile and knowledge pages."""

from sixsentences_server.api.writing import (
    chat,
    collaboration,
    compile,
    documents,
    edits,
    knowledge,
    public,
    sources,
    templates,
)

ROUTERS = (
    templates.build_router,
    documents.build_router,
    edits.build_router,
    collaboration.build_router,
    sources.build_router,
    compile.build_router,
    public.build_router,
    chat.build_router,
)
INSTALLERS = (knowledge.install_routes,)

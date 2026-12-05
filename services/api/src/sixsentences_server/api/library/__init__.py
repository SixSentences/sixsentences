"""Library service: documents, captures, imports, shares and reference connectors."""

from sixsentences_server.api.library import (
    annotations,
    capture,
    citations,
    documents,
    enrichments,
    imports,
    references,
    run_documents,
    shares,
    translations,
    web_sources,
)

ROUTERS = (
    capture.build_router,
    imports.build_router,
    references.build_router,
    documents.build_router,
    run_documents.build_router,
    shares.build_router,
    citations.build_router,
    enrichments.build_router,
    annotations.build_router,
    translations.build_router,
    web_sources.build_router,
)
INSTALLERS = ()

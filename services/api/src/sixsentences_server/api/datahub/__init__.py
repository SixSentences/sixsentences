"""Data Hub service: datasets, figures, analyses and repository analyses."""

from sixsentences_server.api.datahub import (
    analyses,
    datasets,
    figures,
    repository_analyses,
    repository_connections,
)

ROUTERS = (
    analyses.build_router,
    datasets.build_router,
    repository_connections.build_router,
    repository_analyses.build_router,
    figures.build_router,
)
INSTALLERS = ()

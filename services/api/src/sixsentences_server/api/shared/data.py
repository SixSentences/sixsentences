"""Data helpers used by several services; they become service APIs once databases separate."""

from datetime import UTC
from pathlib import Path
from typing import Any

from sixsentences_server.config import get_settings
from sixsentences_server.core.db import FigureRow, ResearchDatasetRow, Run


def _dataset_path(dataset_id: int, filename: str) -> Path:
    directory = get_settings().data_dir / "datasets"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{dataset_id}-{Path(filename).name}"


def _dataset_version_path(dataset_id: int, version: int, filename: str) -> Path:
    directory = get_settings().data_dir / "datasets" / "versions" / str(dataset_id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"v{version}-{Path(filename).name}"


def _dataset_json(row: ResearchDatasetRow, *, full: bool) -> dict[str, Any]:
    profile = dict(row.profile or {})
    payload: dict[str, Any] = {
        "id": row.id,
        "public_id": row.public_id,
        "project_id": row.project_id,
        "name": row.name,
        "filename": row.filename,
        "description": row.description,
        "provenance": row.provenance,
        "license": row.license,
        "format": row.format,
        "row_count": row.row_count,
        "column_count": len(profile.get("columns") or []),
        "byte_size": row.byte_size,
        "columns": profile.get("columns") or [],
        "preview": profile.get("preview") or [],
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }
    if full:
        payload["profiled_rows"] = profile.get("profiled_rows", 0)
    return payload


def _figure_path(figure_id: int) -> Path:
    directory = get_settings().data_dir / "figures"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{figure_id}.png"


def _public_figure_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Return presentation metadata without internal execution identifiers."""
    source = dict(config or {})
    allowed = {
        "title",
        "kind",
        "resolution",
        "aspect_ratio",
        "review_passes",
        "format_version",
        "pipeline",
        "active_stage",
        "is_example",
        "example_key",
        "dataset_id",
        "dataset_name",
        "chart_kind",
        "meta_chart",
        "x_column",
        "y_column",
        "exact",
        "source",
        "has_input_image",
        "writer_document_id",
        "writer_message_id",
        "writer_attachments",
        "repository",
    }
    public = {key: source[key] for key in allowed if key in source}
    if "repository" in public:
        repository = dict(public.get("repository") or {})
        repository_fields = (
            {
                "repository_access",
                "diagram_kind",
                "verification_status",
                "spec_node_count",
                "spec_edge_count",
            }
            if repository.get("repository_access") == "private"
            else {
                "analysis_id",
                "repository_access",
                "owner",
                "name",
                "repository_url",
                "commit_sha",
                "archive_sha256",
                "ref",
                "subpath",
                "diagram_kind",
                "verification_status",
                "spec_node_count",
                "spec_edge_count",
            }
        )
        public["repository"] = {
            key: repository[key] for key in repository_fields if key in repository
        }
    return public


def _figure_json(fig: FigureRow, run: Run | None) -> dict[str, Any]:
    created_at = fig.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return {
        "id": fig.id,
        "public_id": fig.public_id,
        "project_id": fig.project_id,
        "repository_analysis_id": str(
            (fig.config or {}).get("repository", {}).get("analysis_id") or ""
        )
        or None
        if fig.repository_analysis_id is not None
        and (fig.config or {}).get("repository", {}).get("repository_access") != "private"
        else None,
        "prompt": fig.prompt,
        "status": fig.status,
        "error": fig.error,
        "config": _public_figure_config(fig.config),
        "byte_size": fig.byte_size,
        "created_at": created_at.isoformat(),
        "run": {
            "public_id": run.public_id,
            "label": (run.title or run.question or "")[:120],
        }
        if run is not None
        else None,
    }

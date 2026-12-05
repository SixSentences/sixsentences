"""Data Hub service: helpers helpers."""

import copy
import re
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    RepositoryAnalysisRow,
    RepositoryConnectionRow,
    ResearchDatasetRow,
    db_session,
)
from sixsentences_server.core.entitlements import finish_ai_action
from sixsentences_server.repositories.schemas import grounding_sha256, safe_derived_display_label

_REPOSITORY_FIGURE_STYLE_BRIEF = "Create a restrained academic styled variant of the supplied canonical repository topology. Preserve every supplied component, label, relationship, endpoint and direction. Use a clear bounded layout and colorblind-safe palette; add no facts."


_PRIVATE_DERIVED_HASH_LABEL = re.compile(
    "(?P<prefix>Component|file|dep)-(?:[0-9a-f]{8}(?![0-9a-f])|[0-9a-f]{10})",
    re.IGNORECASE,
)


def _owned_dataset(session: Session, dataset_id: str, ctx: AuthContext) -> ResearchDatasetRow:
    row = session.scalar(
        select(ResearchDatasetRow).where(
            ResearchDatasetRow.public_id == dataset_id,
            ResearchDatasetRow.org_id == ctx.org_id,
        )
    )
    if row is None and dataset_id.isdigit():
        row = session.get(ResearchDatasetRow, int(dataset_id))
    if row is None or row.org_id != ctx.org_id:
        raise HTTPException(404, "dataset not found")
    return row


def _owned_repository_connection(
    session: Session, connection_id: str, ctx: AuthContext, *, lock: bool = False
) -> RepositoryConnectionRow:
    statement = select(RepositoryConnectionRow).where(
        RepositoryConnectionRow.public_id == connection_id,
        RepositoryConnectionRow.org_id == ctx.org_id,
        RepositoryConnectionRow.creator_user_id == ctx.user_id,
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    row = session.scalar(statement)
    if row is None:
        raise HTTPException(
            404,
            {
                "code": "repository_connection_not_found",
                "message": "Repository connection not found.",
            },
        )
    return row


def _owned_repository_analysis(
    session: Session, analysis_id: str, ctx: AuthContext, *, lock: bool = False
) -> RepositoryAnalysisRow:
    statement = select(RepositoryAnalysisRow).where(
        RepositoryAnalysisRow.public_id == analysis_id,
        RepositoryAnalysisRow.org_id == ctx.org_id,
        RepositoryAnalysisRow.creator_user_id == ctx.user_id,
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    row = session.scalar(statement)
    if row is None:
        raise HTTPException(404, "repository analysis not found")
    return row


def _private_downstream_repository_values(
    row: RepositoryAnalysisRow,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Project exact private evidence locators out of downstream display labels."""
    spec_value = copy.deepcopy(dict(row.diagram_spec or {}))
    evidence_value = copy.deepcopy(list(row.evidence or []))
    if row.repository_access != "private":
        return (spec_value, evidence_value)
    paths = {
        str(record.get("path") or "").casefold(): str(record.get("path") or "")
        for record in evidence_value
        if isinstance(record, dict) and str(record.get("path") or "")
    }
    path_replacements: dict[str, str] = {}
    for source_path in paths.values():
        basename = safe_derived_display_label(PurePosixPath(source_path).name or "component")
        path_replacements[source_path] = _PRIVATE_DERIVED_HASH_LABEL.sub("\\g<prefix>", basename)
    nodes = spec_value.get("nodes")
    if not isinstance(nodes, list):
        return (spec_value, evidence_value)
    for ordinal, node in enumerate(nodes, start=1):
        if not isinstance(node, dict):
            continue
        label = str(node.get("label") or "")
        full_path = paths.get(label.casefold())
        if not full_path and _PRIVATE_DERIVED_HASH_LABEL.search(label) is None:
            continue
        replacement = _PRIVATE_DERIVED_HASH_LABEL.sub(f"\\g<prefix>-{ordinal}", label)
        if full_path or replacement.casefold() in paths:
            basename = safe_derived_display_label(
                PurePosixPath(full_path or label).name or "component"
            )
            basename = _PRIVATE_DERIVED_HASH_LABEL.sub("\\g<prefix>", basename)
            replacement = ""
            for offset in range(len(paths) + 16):
                suffix = f"-Component-{ordinal + offset}"
                candidate = f"{basename[: 60 - len(suffix)]}{suffix}"
                if candidate.casefold() not in paths:
                    replacement = candidate
                    break
        if not replacement:
            raise ValueError("private repository label projection failed")
        node["label"] = replacement
        if full_path:
            path_replacements[full_path] = replacement
        supporting_ids = {str(evidence_id) for evidence_id in list(node.get("evidence_ids") or [])}
        annotation = f"; canonical display label {replacement};"
        for record in evidence_value:
            if not isinstance(record, dict) or str(record.get("id") or "") not in supporting_ids:
                continue
            summary = str(record.get("summary") or "")
            for source_path, safe_label in path_replacements.items():
                summary = re.sub(re.escape(source_path), safe_label, summary, flags=re.IGNORECASE)
            record["summary"] = summary[: 500 - len(annotation)].rstrip() + annotation
    for record in evidence_value:
        if not isinstance(record, dict):
            continue
        summary = str(record.get("summary") or "")
        for full_path, replacement in path_replacements.items():
            summary = re.sub(re.escape(full_path), replacement, summary, flags=re.IGNORECASE)
        record["summary"] = summary
    return (spec_value, evidence_value)


def _figure_input_file(figure_id: int) -> Path:
    """The author-supplied redraw source next to the figure's own PNG."""
    directory = get_settings().data_dir / "figures"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{figure_id}-input.png"


def _repository_figure_config(row: RepositoryAnalysisRow) -> dict[str, Any]:
    diagram_spec = dict(row.diagram_spec or {})
    if row.repository_access == "private":
        return {
            "repository_access": "private",
            "diagram_kind": row.diagram_kind,
            "verification_status": "styled_variant",
            "spec_node_count": len(list(diagram_spec.get("nodes") or [])),
            "spec_edge_count": len(list(diagram_spec.get("edges") or [])),
        }
    return {
        "analysis_id": row.public_id,
        "repository_access": "public",
        "owner": row.owner,
        "name": row.name,
        "repository_url": row.repository_url,
        "commit_sha": row.commit_sha,
        "archive_sha256": row.archive_sha256,
        "ref": row.ref,
        "subpath": row.subpath,
        "diagram_kind": row.diagram_kind,
        "verification_status": "styled_variant",
        "spec_node_count": len(list(diagram_spec.get("nodes") or [])),
        "spec_edge_count": len(list(diagram_spec.get("edges") or [])),
    }


def _repository_provenance_envelope(
    row: RepositoryAnalysisRow, grounding: dict[str, object]
) -> dict[str, object]:
    """Bind immutable repository identity and coverage to the spec snapshot."""
    repository = _repository_figure_config(row)
    if row.repository_access == "private":
        safe_grounding: dict[str, object] = {
            "verification_status": "evidence_backed",
            "grounding_sha256": grounding_sha256(grounding),
            "spec_node_count": repository["spec_node_count"],
            "spec_edge_count": repository["spec_edge_count"],
        }
        return {
            "contract_version": 1,
            "repository": repository,
            "grounding": safe_grounding,
        }
    return {
        "contract_version": 1,
        "repository": repository,
        "coverage": dict(row.coverage or {}),
        "grounding": grounding,
    }


def _repository_analysis_cancelled(analysis_id: int) -> bool:
    with db_session() as session:
        row = session.get(RepositoryAnalysisRow, analysis_id)
        return row is None or row.cancel_requested or row.status == "cancelled"


def _repository_analysis_stop_requested(analysis_id: int) -> bool:
    """Report cancellation or the operator egress kill switch without writing."""
    return not get_settings().repository_analysis_enabled or _repository_analysis_cancelled(
        analysis_id
    )


def _terminalize_repository_analysis_if_disabled(analysis_id: int) -> bool:
    """Durably cancel one active receipt when the operator disables the feature."""
    if get_settings().repository_analysis_enabled:
        return False
    with db_session() as session:
        row = session.scalar(
            select(RepositoryAnalysisRow)
            .where(RepositoryAnalysisRow.id == analysis_id)
            .with_for_update()
        )
        if row is not None and row.status in {"queued", "fetching", "analyzing"}:
            row.status = "cancelled"
            row.cancel_requested = True
            row.error = "Repository analysis is disabled by the operator."
            row.error_code = "repository_analysis_disabled"
            row.finished_at = datetime.now(UTC)
            row.updated_at = row.finished_at
            finish_ai_action(session, row.action_id, status="cancelled")
    return True

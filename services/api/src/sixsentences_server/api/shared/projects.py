"""Projects helpers used by several services; they become service APIs once databases separate."""

from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import Project, ProjectEventRow


def _owned_project(
    session: Session, project_id: int, ctx: AuthContext, *, lock: bool = False
) -> Project:
    statement = select(Project).where(Project.id == project_id, Project.org_id == ctx.org_id)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    project = session.scalar(statement)
    if project is None or project.org_id != ctx.org_id:
        raise HTTPException(404, "project not found")
    return project


def _project_json(project: Project) -> dict[str, Any]:
    return {
        "id": project.id,
        "name": project.name,
        "description": project.description,
        "kind": project.kind,
        "phase": project.phase,
        "status": project.status,
        "question": project.question,
        "hypothesis": project.hypothesis,
        "metadata": dict(project.metadata_json or {}),
        "created_at": project.created_at.isoformat(),
        "updated_at": project.updated_at.isoformat(),
    }


def _project_event(
    session: Session,
    project: Project,
    ctx: AuthContext,
    event: str,
    payload: dict[str, Any],
) -> None:
    session.add(
        ProjectEventRow(
            org_id=ctx.org_id,
            project_id=project.id,
            user_id=ctx.user_id,
            event=event,
            payload=payload,
        )
    )

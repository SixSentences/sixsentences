"""Data Hub service: analyses routes (2 operations under /analyses, /projects)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.datahub.helpers import _owned_dataset
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.projects import _owned_project, _project_event
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import AnalysisRecipeRow, DatasetVersionRow, db_session
from sixsentences_server.research_data import DatasetImportError, run_analysis
from sixsentences_server.writer.intelligence import render_analysis_latex


class AnalysisRecipeCreate(BaseModel):
    dataset_id: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=240)
    kind: str = Field(default="summary", max_length=40)
    definition: dict[str, Any] = Field(default_factory=dict)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the analyses routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/analyses/{analysis_id}/latex")
    def analysis_latex(
        analysis_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """One analysis as a refreshable LaTeX block (macros plus any table)."""
        with db_session() as session:
            recipe = session.scalar(
                select(AnalysisRecipeRow).where(
                    AnalysisRecipeRow.public_id == analysis_id,
                    AnalysisRecipeRow.org_id == ctx.org_id,
                )
            )
            if recipe is None and analysis_id.isdigit():
                recipe = session.get(AnalysisRecipeRow, int(analysis_id))
                if recipe is not None and recipe.org_id != ctx.org_id:
                    recipe = None
            if recipe is None:
                raise HTTPException(404, "analysis not found")
            item = {
                "public_id": recipe.public_id,
                "name": recipe.name,
                "dataset_version": recipe.dataset_version,
                "result": dict(recipe.result or {}),
            }
            return {
                "public_id": recipe.public_id,
                "name": recipe.name,
                "kind": recipe.kind,
                "latex": render_analysis_latex(item),
            }

    @router.post("/projects/{project_id}/analyses", status_code=201)
    def create_analysis_recipe(
        project_id: int,
        body: AnalysisRecipeCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            dataset = _owned_dataset(session, body.dataset_id, ctx)
            version = (
                session.scalar(
                    select(func.max(DatasetVersionRow.version)).where(
                        DatasetVersionRow.dataset_id == dataset.id
                    )
                )
                or 1
            )
            try:
                result = run_analysis(
                    dict(dataset.profile or {}),
                    kind=body.kind,
                    definition=body.definition,
                )
            except DatasetImportError as exc:
                raise HTTPException(422, str(exc)) from exc
            row = AnalysisRecipeRow(
                org_id=ctx.org_id,
                project_id=project.id,
                dataset_id=dataset.id,
                dataset_version=version,
                name=body.name.strip(),
                kind=body.kind,
                definition=body.definition,
                result=result,
                status="ready",
                created_by=ctx.user_id,
            )
            session.add(row)
            session.flush()
            _project_event(session, project, ctx, "analysis_created", {"analysis_id": row.id})
            return {
                "id": row.id,
                "public_id": row.public_id,
                "dataset_version": row.dataset_version,
                "name": row.name,
                "status": row.status,
            }

    return router

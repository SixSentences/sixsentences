"""Identity service: projects routes (4 operations under /projects)."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.documents import _cleanup_document_checksums
from sixsentences_server.api.shared.projects import _owned_project, _project_event, _project_json
from sixsentences_server.api.shared.runs import _delete_run_rows
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    AnalysisRecipeRow,
    BrainstormProjectDocumentRow,
    BrainstormProjectSynthesisRow,
    ClaimEvidenceRow,
    DocumentRow,
    EvidenceClaimRow,
    FigureRow,
    InterviewRow,
    KnowledgePageRow,
    LibraryAccessGrantRow,
    LibraryWebSourceRow,
    LiveCompanionSessionRow,
    Project,
    ProjectEventRow,
    ProjectTaskRow,
    ProtocolRow,
    RepositoryAnalysisRow,
    ResearchDatasetRow,
    RiskOfBiasRow,
    Run,
    StudyRow,
    SubmissionRow,
    SurveyRow,
    User,
    VoiceStudyRow,
    WriterDocumentRow,
    db_session,
)
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.core.entitlements import finish_ai_action
from sixsentences_server.jobs import cancel_project_brainstorm_jobs


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=8000)
    kind: str | None = Field(default=None, max_length=40)
    phase: str | None = Field(default=None, max_length=40)
    status: str | None = Field(default=None, pattern="^(active|paused|complete|archived)$")
    question: str | None = Field(default=None, max_length=8000)
    hypothesis: str | None = Field(default=None, max_length=8000)
    metadata: dict[str, Any] | None = None


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=8000)
    kind: str = Field(default="research", max_length=40)
    question: str = Field(default="", max_length=8000)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the projects routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/projects")
    def create_project(
        body: ProjectCreate, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            project = Project(
                org_id=ctx.org_id,
                name=body.name.strip(),
                description=body.description.strip(),
                kind=body.kind.strip() or "research",
                question=body.question.strip(),
            )
            session.add(project)
            session.flush()
            _project_event(session, project, ctx, "project_created", {"name": project.name})
            return _project_json(project)

    @router.get("/projects")
    def list_projects(
        limit: int = 200, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            projects = session.scalars(
                select(Project)
                .where(Project.org_id == ctx.org_id)
                .order_by(Project.updated_at.desc())
                .limit(max(1, min(limit, 500)))
            ).all()
            return [_project_json(project) for project in projects]

    @router.patch("/projects/{project_id}")
    def update_project(
        project_id: int, body: ProjectUpdate, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            changed: list[str] = []
            for field in (
                "name",
                "description",
                "kind",
                "phase",
                "status",
                "question",
                "hypothesis",
            ):
                value = getattr(body, field)
                if value is not None:
                    setattr(project, field, value.strip())
                    changed.append(field)
            if body.metadata is not None:
                project.metadata_json = body.metadata
                changed.append("metadata")
            _project_event(session, project, ctx, "project_updated", {"fields": changed})
            session.flush()
            return _project_json(project)

    @router.delete("/projects/{project_id}")
    def delete_project(project_id: int, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """Delete a project and every run in it (a running run blocks this)."""
        if ctx.token_kind != "session":
            raise HTTPException(
                403,
                {
                    "code": "project_delete_owner_required",
                    "message": "Deleting a shared project requires the workspace owner.",
                },
            )
        removable_checksums: set[str] = set()
        with db_session() as session:
            actor = session.get(User, ctx.user_id)
            if actor is None or actor.org_id != ctx.org_id or actor.role != "owner":
                raise HTTPException(
                    403,
                    {
                        "code": "project_delete_owner_required",
                        "message": "Deleting a shared project requires the workspace owner.",
                    },
                )
            project = _owned_project(session, project_id, ctx)
            locked_project = session.scalar(
                select(Project)
                .where(Project.id == project.id, Project.org_id == ctx.org_id)
                .with_for_update()
            )
            if locked_project is None:
                raise HTTPException(404, "project not found")
            project = locked_project
            project_runs = session.scalars(select(Run).where(Run.project_id == project_id)).all()
            runs: list[Run] = []
            for run in project_runs:
                if _run_visible_to_user(run, ctx.user_id):
                    runs.append(run)
                else:
                    run.project_id = None
            if any(r.status == "running" for r in runs):
                raise HTTPException(409, "a run in this project is still running; cancel it first")
            document_statement = (
                select(BrainstormProjectDocumentRow)
                .where(
                    BrainstormProjectDocumentRow.org_id == ctx.org_id,
                    BrainstormProjectDocumentRow.project_id == project_id,
                )
                .order_by(
                    BrainstormProjectDocumentRow.user_id,
                    BrainstormProjectDocumentRow.id,
                )
            )
            if session.get_bind().dialect.name != "sqlite":
                document_statement = document_statement.with_for_update()
            session.scalars(document_statement).all()
            synthesis_statement = (
                select(BrainstormProjectSynthesisRow)
                .where(
                    BrainstormProjectSynthesisRow.org_id == ctx.org_id,
                    BrainstormProjectSynthesisRow.project_id == project_id,
                    BrainstormProjectSynthesisRow.status == "pending",
                )
                .order_by(BrainstormProjectSynthesisRow.id)
            )
            if session.get_bind().dialect.name != "sqlite":
                synthesis_statement = synthesis_statement.with_for_update()
            pending_project_syntheses = list(session.scalars(synthesis_statement).all())
            cancel_project_brainstorm_jobs(session, [row.id for row in pending_project_syntheses])
            for synthesis in pending_project_syntheses:
                finish_ai_action(session, synthesis.action_id, status="cancelled")
            for run in runs:
                removable_checksums.update(_delete_run_rows(session, run))
            claim_ids = session.scalars(
                select(EvidenceClaimRow.id).where(EvidenceClaimRow.project_id == project_id)
            ).all()
            if claim_ids:
                session.execute(
                    delete(ClaimEvidenceRow).where(ClaimEvidenceRow.claim_id.in_(claim_ids))
                )
            for child_model in (
                BrainstormProjectSynthesisRow,
                BrainstormProjectDocumentRow,
                SubmissionRow,
                EvidenceClaimRow,
                RiskOfBiasRow,
                AnalysisRecipeRow,
                LibraryAccessGrantRow,
                ProjectEventRow,
                ProjectTaskRow,
                StudyRow,
            ):
                session.execute(delete(child_model).where(child_model.project_id == project_id))
            for linked_model in (
                WriterDocumentRow,
                ResearchDatasetRow,
                LiveCompanionSessionRow,
                LibraryWebSourceRow,
                FigureRow,
                RepositoryAnalysisRow,
                DocumentRow,
                SurveyRow,
                InterviewRow,
                VoiceStudyRow,
                ProtocolRow,
            ):
                session.execute(
                    update(linked_model)
                    .where(linked_model.project_id == project_id)
                    .values(project_id=None)
                )
            session.execute(
                update(KnowledgePageRow)
                .where(
                    KnowledgePageRow.org_id == ctx.org_id,
                    KnowledgePageRow.project_id == project_id,
                )
                .values(
                    project_id=None,
                    revision=KnowledgePageRow.revision + 1,
                    updated_at=datetime.now(UTC),
                )
            )
            session.delete(project)
            deleted_runs = len(runs)
        _cleanup_document_checksums(removable_checksums)
        return {"deleted": project_id, "runs_deleted": deleted_runs}

    return router

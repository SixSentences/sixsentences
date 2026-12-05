"""Review service: projects routes (12 operations under /projects)."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.helpers import (
    ClaimCreate,
    ClaimEvidenceCreate,
    ClaimPatch,
    _claim_json,
)
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.data import _dataset_json, _figure_json
from sixsentences_server.api.shared.documents import _capture_year, _library_web_source_json
from sixsentences_server.api.shared.projects import _owned_project, _project_event, _project_json
from sixsentences_server.api.shared.runs import _owned_run
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    AnalysisRecipeRow,
    BrowserCapturedPaperMetadataRow,
    ClaimEvidenceRow,
    DocumentRow,
    EvidenceClaimRow,
    FigureRow,
    InterviewRow,
    LibraryWebSourceRow,
    ProjectEventRow,
    ProjectTaskRow,
    ResearchDatasetRow,
    RiskOfBiasRow,
    Run,
    StudyRow,
    SubmissionRow,
    SurveyResponseRow,
    SurveyRow,
    User,
    WorkRow,
    WriterDocumentRow,
    db_session,
)
from sixsentences_server.core.db import companion_paper_run_owner as _companion_paper_run_owner
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user


class StudyCreate(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    design: str = Field(default="not_specified", max_length=80)
    status: str = Field(default="candidate", max_length=24)
    registry_id: str = Field(default="", max_length=120)
    population: str = Field(default="", max_length=4000)
    intervention: str = Field(default="", max_length=4000)
    comparator: str = Field(default="", max_length=4000)
    outcomes: list[str] = Field(default_factory=list, max_length=100)
    report_work_ids: list[str] = Field(default_factory=list, max_length=100)
    identifiers: dict[str, Any] = Field(default_factory=dict)
    notes: str = Field(default="", max_length=8000)


class StudyPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    design: str | None = Field(default=None, max_length=80)
    status: str | None = Field(default=None, max_length=24)
    registry_id: str | None = Field(default=None, max_length=120)
    population: str | None = Field(default=None, max_length=4000)
    intervention: str | None = Field(default=None, max_length=4000)
    comparator: str | None = Field(default=None, max_length=4000)
    outcomes: list[str] | None = Field(default=None, max_length=100)
    report_work_ids: list[str] | None = Field(default=None, max_length=100)
    identifiers: dict[str, Any] | None = None
    notes: str | None = Field(default=None, max_length=8000)


class ProjectTaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=4000)
    priority: str = Field(default="normal", pattern="^(low|normal|high|critical)$")
    assignee_user_id: int | None = None
    due_at: datetime | None = None
    linked_type: str = Field(default="project", max_length=40)
    linked_id: str = Field(default="", max_length=80)


class ProjectTaskPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=4000)
    status: str | None = Field(default=None, pattern="^(open|doing|blocked|done)$")
    priority: str | None = Field(default=None, pattern="^(low|normal|high|critical)$")
    assignee_user_id: int | None = None
    due_at: datetime | None = None


class RiskOfBiasCreate(BaseModel):
    study_id: int | None = None
    run_id: int | None = None
    work_id: str = Field(default="", max_length=64)
    tool: str = Field(default="rob2", max_length=40)
    overall: str = Field(default="some_concerns", max_length=40)
    domains: list[dict[str, Any]] = Field(default_factory=list, max_length=30)
    rationale: str = Field(default="", max_length=8000)
    status: str = Field(default="draft", pattern="^(draft|final)$")


class SubmissionCreate(BaseModel):
    journal: str = Field(default="", max_length=240)
    article_type: str = Field(default="Article", max_length=120)
    writer_document_id: int | None = None
    target_date: datetime | None = None
    checklist: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SubmissionPatch(BaseModel):
    journal: str | None = Field(default=None, max_length=240)
    article_type: str | None = Field(default=None, max_length=120)
    status: str | None = Field(default=None, max_length=24)
    target_date: datetime | None = None
    checklist: list[dict[str, Any]] | None = Field(default=None, max_length=100)
    metadata: dict[str, Any] | None = None


def _study_json(row: StudyRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "public_id": row.public_id,
        "title": row.title,
        "design": row.design,
        "status": row.status,
        "registry_id": row.registry_id,
        "population": row.population,
        "intervention": row.intervention,
        "comparator": row.comparator,
        "outcomes": list(row.outcomes or []),
        "report_work_ids": list(row.report_work_ids or []),
        "identifiers": dict(row.identifiers or {}),
        "notes": row.notes,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _task_json(row: ProjectTaskRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": row.title,
        "description": row.description,
        "status": row.status,
        "priority": row.priority,
        "assignee_user_id": row.assignee_user_id,
        "due_at": row.due_at.isoformat() if row.due_at else None,
        "linked_type": row.linked_type,
        "linked_id": row.linked_id,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _submission_json(row: SubmissionRow) -> dict[str, Any]:
    checklist = list(row.checklist or [])
    return {
        "id": row.id,
        "public_id": row.public_id,
        "journal": row.journal,
        "article_type": row.article_type,
        "status": row.status,
        "writer_document_id": row.writer_document_id,
        "target_date": row.target_date.isoformat() if row.target_date else None,
        "checklist": checklist,
        "metadata": dict(row.metadata_json or {}),
        "completed": sum(bool(item.get("complete")) for item in checklist),
        "total": len(checklist),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def project_workspace(project_id: int, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    with db_session() as session:
        project = _owned_project(session, project_id, ctx)
        studies = session.scalars(
            select(StudyRow)
            .where(StudyRow.project_id == project.id, StudyRow.org_id == ctx.org_id)
            .order_by(StudyRow.updated_at.desc())
        ).all()
        tasks = session.scalars(
            select(ProjectTaskRow)
            .where(
                ProjectTaskRow.project_id == project.id,
                ProjectTaskRow.org_id == ctx.org_id,
            )
            .order_by(ProjectTaskRow.status, ProjectTaskRow.id.desc())
        ).all()
        claims = session.scalars(
            select(EvidenceClaimRow)
            .where(
                EvidenceClaimRow.project_id == project.id,
                EvidenceClaimRow.org_id == ctx.org_id,
            )
            .order_by(EvidenceClaimRow.updated_at.desc())
        ).all()
        claim_ids = [row.id for row in claims]
        links = (
            session.scalars(
                select(ClaimEvidenceRow).where(ClaimEvidenceRow.claim_id.in_(claim_ids))
            ).all()
            if claim_ids
            else []
        )
        links_by_claim: dict[int, list[ClaimEvidenceRow]] = {}
        for link in links:
            links_by_claim.setdefault(link.claim_id, []).append(link)
        bias = session.scalars(
            select(RiskOfBiasRow)
            .where(
                RiskOfBiasRow.project_id == project.id,
                RiskOfBiasRow.org_id == ctx.org_id,
            )
            .order_by(RiskOfBiasRow.updated_at.desc())
        ).all()
        analyses = session.scalars(
            select(AnalysisRecipeRow)
            .where(
                AnalysisRecipeRow.project_id == project.id,
                AnalysisRecipeRow.org_id == ctx.org_id,
            )
            .order_by(AnalysisRecipeRow.updated_at.desc())
        ).all()
        submissions = session.scalars(
            select(SubmissionRow)
            .where(
                SubmissionRow.project_id == project.id,
                SubmissionRow.org_id == ctx.org_id,
            )
            .order_by(SubmissionRow.updated_at.desc())
        ).all()
        runs = session.scalars(
            select(Run).where(Run.project_id == project.id).order_by(Run.id.desc())
        ).all()
        runs = [run for run in runs if _run_visible_to_user(run, ctx.user_id)]
        datasets = session.scalars(
            select(ResearchDatasetRow)
            .where(ResearchDatasetRow.project_id == project.id)
            .order_by(ResearchDatasetRow.updated_at.desc())
        ).all()
        interviews = session.scalars(
            select(InterviewRow)
            .where(
                InterviewRow.project_id == project.id,
                InterviewRow.org_id == ctx.org_id,
            )
            .order_by(InterviewRow.updated_at.desc())
        ).all()
        writers = session.scalars(
            select(WriterDocumentRow)
            .where(WriterDocumentRow.project_id == project.id)
            .order_by(WriterDocumentRow.updated_at.desc())
        ).all()
        figures = session.scalars(
            select(FigureRow)
            .where(FigureRow.project_id == project.id)
            .order_by(FigureRow.id.desc())
        ).all()
        document_rows = session.scalars(
            select(DocumentRow)
            .where(
                DocumentRow.project_id == project.id,
                DocumentRow.org_id == ctx.org_id,
                or_(
                    and_(
                        DocumentRow.checksum.is_not(None),
                        DocumentRow.storage_path.is_not(None),
                    ),
                    and_(
                        DocumentRow.source == "browser_capture",
                        DocumentRow.status == "not_retrieved",
                        DocumentRow.url.is_not(None),
                    ),
                ),
            )
            .order_by(
                DocumentRow.run_id.is_(None).desc(),
                DocumentRow.storage_path.is_not(None).desc(),
                DocumentRow.id,
            )
        ).all()
        library_web_sources = session.scalars(
            select(LibraryWebSourceRow)
            .where(
                LibraryWebSourceRow.project_id == project.id,
                LibraryWebSourceRow.org_id == ctx.org_id,
            )
            .order_by(LibraryWebSourceRow.id.desc())
        ).all()
        documents: list[DocumentRow] = []
        document_identities: set[str] = set()
        for document in document_rows:
            identity = document.checksum or f"work:{document.work_id}"
            if identity in document_identities:
                continue
            document_identities.add(identity)
            documents.append(document)
        document_works = {
            work.id: work
            for work in session.scalars(
                select(WorkRow).where(WorkRow.id.in_([document.work_id for document in documents]))
            ).all()
        }
        project_paper_metadata = {
            row.document_id: row
            for row in session.scalars(
                select(BrowserCapturedPaperMetadataRow).where(
                    BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                    BrowserCapturedPaperMetadataRow.document_id.in_(
                        [document.id for document in documents]
                    ),
                )
            ).all()
        }
        surveys = session.scalars(
            select(SurveyRow)
            .where(SurveyRow.project_id == project.id, SurveyRow.org_id == ctx.org_id)
            .order_by(SurveyRow.updated_at.desc())
        ).all()
        survey_response_counts = (
            {
                survey_id: count
                for survey_id, count in session.execute(
                    select(
                        SurveyResponseRow.survey_id,
                        func.count(SurveyResponseRow.id),
                    )
                    .where(
                        SurveyResponseRow.survey_id.in_([survey.id for survey in surveys]),
                        SurveyResponseRow.org_id == ctx.org_id,
                    )
                    .group_by(SurveyResponseRow.survey_id)
                ).all()
            }
            if surveys
            else {}
        )
        events = session.scalars(
            select(ProjectEventRow)
            .where(ProjectEventRow.project_id == project.id)
            .order_by(ProjectEventRow.id.desc())
            .limit(30)
        ).all()
        unsupported = sum(not links_by_claim.get(claim.id) for claim in claims)
        unverified = sum(
            any(not link.verified for link in links_by_claim.get(claim.id, [])) for claim in claims
        )
        open_tasks = sum(task.status != "done" for task in tasks)
        readiness_checks = [
            ("Research question", bool(project.question)),
            ("Search or protocol", bool(runs)),
            ("Study map", bool(studies)),
            ("Evidence appraisal", bool(bias)),
            ("Data or analysis", bool(datasets or analyses)),
            ("Evidence-backed claims", bool(claims) and unsupported == 0),
            ("Manuscript", bool(writers)),
            ("Submission package", bool(submissions)),
        ]
        ready = sum((value for _, value in readiness_checks))
        next_actions = [
            {"label": label, "reason": "Not recorded in this project yet."}
            for label, value in readiness_checks
            if not value
        ][:4]
        if unverified:
            next_actions.insert(
                0,
                {
                    "label": "Verify claim evidence",
                    "reason": f"{unverified} claim(s) still contain unverified support.",
                },
            )
        return {
            "project": _project_json(project),
            "readiness": {
                "score": round(ready / len(readiness_checks) * 100),
                "ready": ready,
                "total": len(readiness_checks),
                "checks": [{"label": label, "ready": value} for label, value in readiness_checks],
                "next_actions": next_actions[:4],
            },
            "counts": {
                "runs": len(runs),
                "studies": len(studies),
                "datasets": len(datasets),
                "interviews": len(interviews),
                "analyses": len(analyses),
                "claims": len(claims),
                "unsupported_claims": unsupported,
                "writers": len(writers),
                "figures": len(figures),
                "documents": len(documents),
                "web_sources": len(library_web_sources),
                "surveys": len(surveys),
                "open_tasks": open_tasks,
            },
            "studies": [_study_json(row) for row in studies],
            "tasks": [_task_json(row) for row in tasks],
            "claims": [_claim_json(row, links_by_claim.get(row.id, [])) for row in claims],
            "risk_of_bias": [
                {
                    "id": row.id,
                    "study_id": row.study_id,
                    "run_id": row.run_id,
                    "work_id": row.work_id,
                    "tool": row.tool,
                    "overall": row.overall,
                    "domains": list(row.domains or []),
                    "rationale": row.rationale,
                    "status": row.status,
                    "reviewer_user_id": row.reviewer_user_id,
                }
                for row in bias
            ],
            "analyses": [
                {
                    "id": row.id,
                    "public_id": row.public_id,
                    "dataset_id": row.dataset_id,
                    "dataset_version": row.dataset_version,
                    "name": row.name,
                    "kind": row.kind,
                    "definition": dict(row.definition or {}),
                    "result": dict(row.result or {}),
                    "status": row.status,
                }
                for row in analyses
            ],
            "submissions": [_submission_json(row) for row in submissions],
            "runs": [
                {
                    "id": row.id,
                    "public_id": row.public_id,
                    "title": row.title or row.question,
                    "status": row.status,
                }
                for row in runs
            ],
            "datasets": [_dataset_json(row, full=False) for row in datasets],
            "interviews": [
                {
                    "id": row.public_id,
                    "title": row.title,
                    "kind": row.kind,
                    "status": row.status,
                    "duration_ms": row.duration_ms,
                    "created_at": row.created_at.isoformat(),
                }
                for row in interviews
            ],
            "writers": [
                {
                    "id": row.id,
                    "public_id": row.public_id,
                    "title": row.title,
                    "compile_status": row.compile_status,
                    "updated_at": row.updated_at.isoformat(),
                }
                for row in writers
            ],
            "figures": [_figure_json(row, None) for row in figures],
            "documents": [
                {
                    "id": row.id,
                    "work_id": row.work_id,
                    "title": project_paper_metadata[row.id].title
                    if row.id in project_paper_metadata
                    else document_works[row.work_id].title
                    if row.work_id in document_works
                    else row.work_id,
                    "year": _capture_year(
                        project_paper_metadata[row.id].published_at,
                        document_works[row.work_id].year if row.work_id in document_works else None,
                    )
                    if row.id in project_paper_metadata
                    else document_works[row.work_id].year
                    if row.work_id in document_works
                    else None,
                    "authors": list(project_paper_metadata[row.id].authors or [])
                    if row.id in project_paper_metadata
                    else list((document_works[row.work_id].payload or {}).get("authors") or [])
                    if row.work_id in document_works
                    else [],
                    "doi": project_paper_metadata[row.id].doi
                    if row.id in project_paper_metadata
                    else document_works[row.work_id].doi
                    if row.work_id in document_works
                    else None,
                    "source": row.source,
                    "url": project_paper_metadata[row.id].source_url
                    if row.id in project_paper_metadata
                    else row.url,
                    "browser_capture": dict(project_paper_metadata[row.id].provenance or {})
                    if row.id in project_paper_metadata
                    else None,
                }
                for row in documents
            ],
            "web_sources": [_library_web_source_json(row) for row in library_web_sources],
            "surveys": [
                {
                    "id": row.public_id,
                    "title": row.title,
                    "status": row.status,
                    "question_count": len(row.questions or []),
                    "response_count": int(survey_response_counts.get(row.id, 0)),
                    "updated_at": row.updated_at.isoformat(),
                }
                for row in surveys
            ],
            "activity": [
                {
                    "id": row.id,
                    "event": row.event,
                    "payload": dict(row.payload or {}),
                    "user_id": row.user_id,
                    "created_at": row.created_at.isoformat(),
                }
                for row in events
            ],
        }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the projects routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    router.get("/projects/{project_id}/workspace")(project_workspace)

    @router.post("/projects/{project_id}/studies", status_code=201)
    def create_study(
        project_id: int, body: StudyCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            row = StudyRow(org_id=ctx.org_id, project_id=project.id, **body.model_dump())
            session.add(row)
            session.flush()
            _project_event(session, project, ctx, "study_created", {"study_id": row.id})
            return _study_json(row)

    @router.patch("/projects/{project_id}/studies/{study_id}")
    def update_study(
        project_id: int,
        study_id: int,
        body: StudyPatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            row = session.get(StudyRow, study_id)
            if row is None or row.project_id != project.id or row.org_id != ctx.org_id:
                raise HTTPException(404, "study not found")
            for field, value in body.model_dump(exclude_unset=True).items():
                setattr(row, field, value)
            _project_event(session, project, ctx, "study_updated", {"study_id": row.id})
            session.flush()
            return _study_json(row)

    @router.post("/projects/{project_id}/tasks", status_code=201)
    def create_project_task(
        project_id: int,
        body: ProjectTaskCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            if body.assignee_user_id is not None:
                assignee = session.get(User, body.assignee_user_id)
                if assignee is None or assignee.org_id != ctx.org_id:
                    raise HTTPException(404, "assignee not found")
            row = ProjectTaskRow(org_id=ctx.org_id, project_id=project.id, **body.model_dump())
            session.add(row)
            session.flush()
            _project_event(session, project, ctx, "task_created", {"task_id": row.id})
            return _task_json(row)

    @router.patch("/projects/{project_id}/tasks/{task_id}")
    def update_project_task(
        project_id: int,
        task_id: int,
        body: ProjectTaskPatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            row = session.get(ProjectTaskRow, task_id)
            if row is None or row.project_id != project.id or row.org_id != ctx.org_id:
                raise HTTPException(404, "task not found")
            for field, value in body.model_dump(exclude_unset=True).items():
                setattr(row, field, value)
            _project_event(
                session,
                project,
                ctx,
                "task_updated",
                {"task_id": row.id, "status": row.status},
            )
            session.flush()
            return _task_json(row)

    @router.post("/projects/{project_id}/risk-of-bias", status_code=201)
    def create_risk_of_bias(
        project_id: int,
        body: RiskOfBiasCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            if body.study_id is not None:
                study = session.get(StudyRow, body.study_id)
                if study is None or study.project_id != project.id:
                    raise HTTPException(404, "study not found")
            if body.run_id is not None:
                run = _owned_run(session, body.run_id, ctx)
                if run.project_id != project.id:
                    raise HTTPException(404, "run not found")
                if _companion_paper_run_owner(run) is not None:
                    raise HTTPException(
                        409,
                        "Private Companion paper chats cannot be linked to shared reviews",
                    )
            row = RiskOfBiasRow(
                org_id=ctx.org_id,
                project_id=project.id,
                reviewer_user_id=ctx.user_id,
                **body.model_dump(),
            )
            session.add(row)
            session.flush()
            _project_event(session, project, ctx, "risk_of_bias_recorded", {"id": row.id})
            return {
                "id": row.id,
                "tool": row.tool,
                "overall": row.overall,
                "status": row.status,
            }

    @router.post("/projects/{project_id}/claims", status_code=201)
    def create_claim(
        project_id: int, body: ClaimCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            if body.writer_document_id is not None:
                writer = session.get(WriterDocumentRow, body.writer_document_id)
                if writer is None or writer.org_id != ctx.org_id:
                    raise HTTPException(404, "writer document not found")
            row = EvidenceClaimRow(
                org_id=ctx.org_id,
                project_id=project.id,
                owner_user_id=ctx.user_id,
                **body.model_dump(),
            )
            session.add(row)
            session.flush()
            _project_event(session, project, ctx, "claim_created", {"claim_id": row.id})
            return _claim_json(row)

    @router.patch("/projects/{project_id}/claims/{claim_id}")
    def update_claim(
        project_id: int,
        claim_id: int,
        body: ClaimPatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            row = session.get(EvidenceClaimRow, claim_id)
            if row is None or row.project_id != project.id or row.org_id != ctx.org_id:
                raise HTTPException(404, "claim not found")
            for field, value in body.model_dump(exclude_unset=True).items():
                setattr(row, field, value)
            links = session.scalars(
                select(ClaimEvidenceRow).where(ClaimEvidenceRow.claim_id == row.id)
            ).all()
            _project_event(session, project, ctx, "claim_updated", {"claim_id": row.id})
            session.flush()
            return _claim_json(row, list(links))

    @router.post("/projects/{project_id}/claims/{claim_id}/evidence", status_code=201)
    def link_claim_evidence(
        project_id: int,
        claim_id: int,
        body: ClaimEvidenceCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            claim = session.get(EvidenceClaimRow, claim_id)
            if claim is None or claim.project_id != project.id or claim.org_id != ctx.org_id:
                raise HTTPException(404, "claim not found")
            row = ClaimEvidenceRow(
                org_id=ctx.org_id,
                claim_id=claim.id,
                created_by=ctx.user_id,
                **body.model_dump(),
            )
            session.add(row)
            session.flush()
            _project_event(
                session,
                project,
                ctx,
                "claim_evidence_linked",
                {"claim_id": claim.id, "evidence_id": row.id},
            )
            return {"id": row.id, **body.model_dump()}

    @router.post("/projects/{project_id}/submissions", status_code=201)
    def create_submission(
        project_id: int,
        body: SubmissionCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        defaults = [
            {"id": "manuscript", "label": "Manuscript compiled", "complete": False},
            {"id": "blinded", "label": "Blinded manuscript", "complete": False},
            {"id": "cover", "label": "Cover letter", "complete": False},
            {"id": "data", "label": "Data and code availability", "complete": False},
            {
                "id": "ethics",
                "label": "Ethics, funding and conflicts",
                "complete": False,
            },
            {"id": "credit", "label": "CRediT author roles", "complete": False},
            {"id": "supplement", "label": "Supplementary files", "complete": False},
        ]
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            if body.writer_document_id is not None:
                writer = session.get(WriterDocumentRow, body.writer_document_id)
                if writer is None or writer.org_id != ctx.org_id:
                    raise HTTPException(404, "writer document not found")
            row = SubmissionRow(
                org_id=ctx.org_id,
                project_id=project.id,
                journal=body.journal.strip(),
                article_type=body.article_type.strip() or "Article",
                writer_document_id=body.writer_document_id,
                target_date=body.target_date,
                checklist=body.checklist or defaults,
                metadata_json=body.metadata,
            )
            session.add(row)
            session.flush()
            _project_event(session, project, ctx, "submission_created", {"id": row.id})
            return _submission_json(row)

    @router.patch("/projects/{project_id}/submissions/{submission_id}")
    def update_submission(
        project_id: int,
        submission_id: int,
        body: SubmissionPatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            project = _owned_project(session, project_id, ctx)
            row = session.get(SubmissionRow, submission_id)
            if row is None or row.project_id != project.id or row.org_id != ctx.org_id:
                raise HTTPException(404, "submission not found")
            values = body.model_dump(exclude_unset=True)
            if "metadata" in values:
                row.metadata_json = values.pop("metadata")
            for field, value in values.items():
                setattr(row, field, value)
            _project_event(session, project, ctx, "submission_updated", {"id": row.id})
            session.flush()
            return _submission_json(row)

    @router.get("/projects/{project_id}/reproducibility")
    def reproducibility_manifest(
        project_id: int, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Self-describing research-object manifest, ready for RO-Crate export."""
        workspace = project_workspace(project_id, ctx)
        return {
            "@context": "https://w3id.org/ro/crate/1.1/context",
            "conformsTo": "https://w3id.org/ro/crate/1.1",
            "generatedAt": datetime.now(UTC).isoformat(),
            "project": workspace["project"],
            "inventory": workspace["counts"],
            "studies": workspace["studies"],
            "datasets": workspace["datasets"],
            "analyses": workspace["analyses"],
            "claims": workspace["claims"],
            "manuscripts": workspace["writers"],
            "figures": workspace["figures"],
            "documents": workspace["documents"],
            "web_sources": workspace["web_sources"],
            "submissions": workspace["submissions"],
            "activity": workspace["activity"],
        }

    return router

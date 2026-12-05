"""Platform service: privacy routes (2 operations under /auth)."""

import base64
import copy
import json
import logging
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.agent_turns import _CREATOR_PRIVATE_AGENT_TURN_KINDS
from sixsentences_server.api.shared.auth import require_session
from sixsentences_server.api.shared.documents import (
    _cleanup_document_checksums,
    _remove_tree_missing_ok,
)
from sixsentences_server.api.shared.entitlements import _finish_resource_actions
from sixsentences_server.api.shared.runs import (
    _cancel_repository_manuscript_turns,
    _delete_run_rows,
)
from sixsentences_server.config import Settings, get_settings
from sixsentences_server.core.auth import AuthContext, verify_password
from sixsentences_server.core.db import (
    AgentEventRow,
    AgentTurnRow,
    AnalysisRecipeRow,
    AuthToken,
    BackgroundJobRow,
    BrainstormProjectDocumentRow,
    BrainstormProjectDocumentSourceRow,
    BrainstormProjectSynthesisRow,
    BrainstormProjectSynthesisSourceRow,
    BrowserCapturedPaperMetadataRow,
    BrowserCaptureReceiptRow,
    CapacityReservationRow,
    ChatMessageRow,
    ChatTurnEventRow,
    ChatTurnRow,
    ClaimEvidenceRow,
    CompanionPaperChatReceiptRow,
    ConversationReviewRow,
    CreditEventRow,
    DatasetMessageRow,
    DatasetVersionRow,
    DocumentAnnotationRow,
    DocumentRow,
    EvidenceClaimRow,
    ExtractionRow,
    FigureRow,
    ImportBatchRow,
    InterviewMessageRow,
    InterviewRow,
    InterviewSegmentRow,
    KnowledgePageRow,
    LibraryAccessGrantRow,
    LibraryWebSourceRow,
    LiveCompanionAskRow,
    LiveCompanionEventRow,
    LiveCompanionSegmentRow,
    LiveCompanionSessionRow,
    LLMCallRow,
    Org,
    PaperEnrichmentRow,
    PersonalPinboardRow,
    Project,
    ProjectEventRow,
    ProjectTaskRow,
    ProtocolRow,
    ProviderCostRow,
    ReferenceConnectorItemRow,
    ReferenceConnectorRow,
    ReportRow,
    RepositoryAnalysisRow,
    RepositoryConnectionRow,
    ResearchDatasetRow,
    RiskOfBiasRow,
    Run,
    RunEvent,
    RunShareRow,
    ScreeningDecisionRow,
    SourceRecordRow,
    StudyRow,
    SubmissionRow,
    SurveyMessageRow,
    SurveyResponseRow,
    SurveyRow,
    User,
    UserLegalEventRow,
    VoiceInviteRow,
    VoiceSessionRow,
    VoiceStudyMessageRow,
    VoiceStudyRow,
    Webhook,
    WebSourceRow,
    WorkRow,
    WriterAssetRow,
    WriterCollaboratorRow,
    WriterCommentRow,
    WriterContributionRow,
    WriterDocumentRow,
    WriterFileRow,
    WriterInterviewContextRow,
    WriterMessageRow,
    WriterPresenceRow,
    WriterShareRow,
    WriterSnapshotRow,
    WriterSourceRow,
    WriterSurveyContextRow,
    WriterTemplateOriginRow,
    WriterTemplateRow,
    WriterTemplateShareRow,
    db_session,
)
from sixsentences_server.core.db import companion_paper_run_owner as _companion_paper_run_owner
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.core.entitlements import finish_ai_action
from sixsentences_server.core.export_manifest import export_schema
from sixsentences_server.jobs import (
    cancel_figure_jobs,
    cancel_live_ask_jobs,
    cancel_paper_enrichment_jobs,
    cancel_project_brainstorm_jobs,
    cancel_repository_analysis_jobs,
)
from sixsentences_server.ops.erasure_ledger import ErasureLedgerError, append_event

_TENANT_PURGE_MODELS = (
    PersonalPinboardRow,
    AgentEventRow,
    AgentTurnRow,
    AnalysisRecipeRow,
    AuthToken,
    BackgroundJobRow,
    CapacityReservationRow,
    BrowserCaptureReceiptRow,
    BrowserCapturedPaperMetadataRow,
    BrainstormProjectSynthesisSourceRow,
    BrainstormProjectDocumentSourceRow,
    BrainstormProjectSynthesisRow,
    BrainstormProjectDocumentRow,
    CompanionPaperChatReceiptRow,
    ChatMessageRow,
    ConversationReviewRow,
    ChatTurnEventRow,
    ChatTurnRow,
    ClaimEvidenceRow,
    CreditEventRow,
    DatasetMessageRow,
    DatasetVersionRow,
    DocumentAnnotationRow,
    DocumentRow,
    EvidenceClaimRow,
    ExtractionRow,
    FigureRow,
    ImportBatchRow,
    InterviewMessageRow,
    InterviewRow,
    InterviewSegmentRow,
    KnowledgePageRow,
    LibraryAccessGrantRow,
    LibraryWebSourceRow,
    LiveCompanionAskRow,
    LiveCompanionEventRow,
    LiveCompanionSegmentRow,
    LiveCompanionSessionRow,
    LLMCallRow,
    PaperEnrichmentRow,
    Project,
    ProjectEventRow,
    ProjectTaskRow,
    ProtocolRow,
    ProviderCostRow,
    ReferenceConnectorItemRow,
    ReferenceConnectorRow,
    ReportRow,
    RepositoryConnectionRow,
    RepositoryAnalysisRow,
    ResearchDatasetRow,
    RiskOfBiasRow,
    Run,
    RunEvent,
    RunShareRow,
    ScreeningDecisionRow,
    SourceRecordRow,
    StudyRow,
    SubmissionRow,
    SurveyMessageRow,
    SurveyResponseRow,
    SurveyRow,
    User,
    UserLegalEventRow,
    VoiceInviteRow,
    VoiceSessionRow,
    VoiceStudyMessageRow,
    VoiceStudyRow,
    Webhook,
    WebSourceRow,
    WriterAssetRow,
    WriterCollaboratorRow,
    WriterCommentRow,
    WriterContributionRow,
    WriterDocumentRow,
    WriterFileRow,
    WriterInterviewContextRow,
    WriterMessageRow,
    WriterPresenceRow,
    WriterShareRow,
    WriterSnapshotRow,
    WriterSourceRow,
    WriterSurveyContextRow,
    WriterTemplateOriginRow,
    WriterTemplateRow,
    WriterTemplateShareRow,
)


_PERSONAL_EXPORT_MODELS = (
    PersonalPinboardRow,
    UserLegalEventRow,
    BrainstormProjectDocumentSourceRow,
    BrainstormProjectDocumentRow,
    BrainstormProjectSynthesisSourceRow,
    BrainstormProjectSynthesisRow,
    CompanionPaperChatReceiptRow,
    ConversationReviewRow,
    KnowledgePageRow,
    LiveCompanionAskRow,
    LiveCompanionEventRow,
    LiveCompanionSegmentRow,
    LiveCompanionSessionRow,
    PaperEnrichmentRow,
    RepositoryConnectionRow,
    RepositoryAnalysisRow,
)


_USER_REFERENCE_NULLIFY_COLUMNS = (
    AnalysisRecipeRow.created_by,
    ChatTurnRow.user_id,
    ClaimEvidenceRow.created_by,
    DatasetVersionRow.created_by,
    DocumentAnnotationRow.user_id,
    EvidenceClaimRow.owner_user_id,
    LibraryAccessGrantRow.created_by_user_id,
    LibraryAccessGrantRow.revoked_by_user_id,
    LibraryWebSourceRow.created_by,
    BrowserCaptureReceiptRow.user_id,
    BrowserCapturedPaperMetadataRow.user_id,
    ProjectEventRow.user_id,
    ProjectTaskRow.assignee_user_id,
    RiskOfBiasRow.reviewer_user_id,
    RunShareRow.created_by,
    WriterCollaboratorRow.added_by,
    WriterDocumentRow.created_by,
    WriterDocumentRow.updated_by,
    WriterFileRow.updated_by,
    WriterShareRow.created_by,
    WriterSnapshotRow.created_by,
    WriterTemplateShareRow.created_by,
)


_USER_REFERENCE_DELETE_MODELS = (
    PersonalPinboardRow,
    UserLegalEventRow,
    AgentTurnRow,
    AuthToken,
    BrainstormProjectDocumentSourceRow,
    BrainstormProjectSynthesisSourceRow,
    BrainstormProjectSynthesisRow,
    BrainstormProjectDocumentRow,
    CompanionPaperChatReceiptRow,
    ConversationReviewRow,
    LiveCompanionAskRow,
    LiveCompanionEventRow,
    LiveCompanionSegmentRow,
    LiveCompanionSessionRow,
    PaperEnrichmentRow,
    ReferenceConnectorRow,
    WriterCollaboratorRow,
    WriterPresenceRow,
)


_USER_REFERENCE_DELETE_COLUMNS = (
    KnowledgePageRow.creator_user_id,
    LibraryAccessGrantRow.grantee_user_id,
    RepositoryConnectionRow.creator_user_id,
    RepositoryAnalysisRow.creator_user_id,
)


def _detach_user_for_deletion(session: Session, user_id: int) -> set[str]:
    """Remove one member without breaking the workspace they contributed to.

    Auth credentials, personal connectors, agent timelines, reports, votes,
    collaboration grants and ephemeral presence are removed. Durable research
    contributions and workspace share links remain usable but lose their user
    reference. Commercial acceptance records remain as content-minimal
    statutory receipts with no account link.
    """
    repository_connection_statement = (
        select(RepositoryConnectionRow)
        .where(RepositoryConnectionRow.creator_user_id == user_id)
        .order_by(RepositoryConnectionRow.id)
    )
    if session.get_bind().dialect.name != "sqlite":
        repository_connection_statement = repository_connection_statement.with_for_update()
    session.scalars(repository_connection_statement).all()
    repository_statement = (
        select(RepositoryAnalysisRow)
        .where(RepositoryAnalysisRow.creator_user_id == user_id)
        .order_by(RepositoryAnalysisRow.id)
    )
    if session.get_bind().dialect.name != "sqlite":
        repository_statement = repository_statement.with_for_update()
    creator_repository_analyses = list(session.scalars(repository_statement).all())
    _cancel_repository_manuscript_turns(session, creator_repository_analyses, purge_terminal=False)
    paper_chat_run_ids = list(
        session.scalars(
            select(CompanionPaperChatReceiptRow.run_id).where(
                CompanionPaperChatReceiptRow.user_id == user_id,
                CompanionPaperChatReceiptRow.run_id.is_not(None),
            )
        ).all()
    )
    removable_checksums: set[str] = set()
    for run_id in paper_chat_run_ids:
        run = session.get(Run, run_id)
        if run is not None:
            removable_checksums.update(_delete_run_rows(session, run))
    pending_asks = list(
        session.scalars(
            select(LiveCompanionAskRow).where(
                LiveCompanionAskRow.user_id == user_id,
                LiveCompanionAskRow.status == "pending",
            )
        ).all()
    )
    cancel_live_ask_jobs(session, [row.id for row in pending_asks])
    for row in pending_asks:
        finish_ai_action(session, row.action_id, status="cancelled")
    document_statement = (
        select(BrainstormProjectDocumentRow)
        .where(BrainstormProjectDocumentRow.user_id == user_id)
        .order_by(BrainstormProjectDocumentRow.project_id, BrainstormProjectDocumentRow.id)
    )
    if session.get_bind().dialect.name != "sqlite":
        document_statement = document_statement.with_for_update()
    session.scalars(document_statement).all()
    synthesis_statement = (
        select(BrainstormProjectSynthesisRow)
        .where(
            BrainstormProjectSynthesisRow.user_id == user_id,
            BrainstormProjectSynthesisRow.status == "pending",
        )
        .order_by(BrainstormProjectSynthesisRow.id)
    )
    if session.get_bind().dialect.name != "sqlite":
        synthesis_statement = synthesis_statement.with_for_update()
    pending_project_syntheses = list(session.scalars(synthesis_statement).all())
    cancel_project_brainstorm_jobs(
        session, [synthesis.id for synthesis in pending_project_syntheses]
    )
    for project_synthesis in pending_project_syntheses:
        finish_ai_action(session, project_synthesis.action_id, status="cancelled")
    active_enrichments = list(
        session.scalars(
            select(PaperEnrichmentRow).where(
                PaperEnrichmentRow.user_id == user_id,
                PaperEnrichmentRow.status.in_(("queued", "running")),
            )
        ).all()
    )
    cancel_paper_enrichment_jobs(session, [row.id for row in active_enrichments])
    active_repository_analyses = [
        row
        for row in creator_repository_analyses
        if row.status in {"queued", "fetching", "analyzing"}
    ]
    cancel_repository_analysis_jobs(session, [row.id for row in active_repository_analyses])
    for repository_analysis in active_repository_analyses:
        finish_ai_action(session, repository_analysis.action_id, status="cancelled")
    repository_analysis_ids = [row.id for row in creator_repository_analyses]
    if repository_analysis_ids:
        pending_figure_statement = (
            select(FigureRow)
            .where(
                FigureRow.repository_analysis_id.in_(repository_analysis_ids),
                FigureRow.status == "pending",
            )
            .order_by(FigureRow.id)
        )
        if session.get_bind().dialect.name != "sqlite":
            pending_figure_statement = pending_figure_statement.with_for_update()
        pending_repository_figures = list(session.scalars(pending_figure_statement).all())
        cancel_figure_jobs(session, [figure.id for figure in pending_repository_figures])
        for figure in pending_repository_figures:
            figure.status = "error"
            figure.error = "Repository grounding was removed before rendering completed."
            _finish_resource_actions(session, "figure", figure.id, status="cancelled")
        session.execute(
            update(FigureRow)
            .where(FigureRow.repository_analysis_id.in_(repository_analysis_ids))
            .values(repository_analysis_id=None)
        )
    connector_ids = select(ReferenceConnectorRow.id).where(ReferenceConnectorRow.user_id == user_id)
    agent_turn_ids = select(AgentTurnRow.id).where(AgentTurnRow.user_id == user_id)
    session.execute(
        delete(ReferenceConnectorItemRow).where(
            ReferenceConnectorItemRow.connector_id.in_(connector_ids)
        )
    )
    session.execute(delete(AgentEventRow).where(AgentEventRow.turn_id.in_(agent_turn_ids)))
    for column in _USER_REFERENCE_NULLIFY_COLUMNS:
        model = column.class_
        session.execute(update(model).where(column == user_id).values({column.key: None}))
    for model in _USER_REFERENCE_DELETE_MODELS:
        session.execute(delete(model).where(model.user_id == user_id))
    for column in _USER_REFERENCE_DELETE_COLUMNS:
        session.execute(delete(column.class_).where(column == user_id))
    return removable_checksums


def _tenant_purge_order() -> list[type[Any]]:
    """Return every tenant model in child-before-parent FK order.

    The explicit model inventory makes code review and retention decisions
    visible. The topological sort prevents the list order itself from becoming
    another fragile, manually maintained foreign-key contract.
    """
    by_table = {model.__tablename__: model for model in _TENANT_PURGE_MODELS}
    dependencies: dict[str, set[str]] = {name: set() for name in by_table}
    indegree = {name: 0 for name in by_table}
    for child_name, model in by_table.items():
        for foreign_key in model.__table__.foreign_keys:
            parent_name = foreign_key.target_fullname.split(".", 1)[0]
            if parent_name == child_name or parent_name not in by_table:
                continue
            if parent_name not in dependencies[child_name]:
                dependencies[child_name].add(parent_name)
                indegree[parent_name] += 1
    ready = sorted((name for name, degree in indegree.items() if degree == 0))
    ordered: list[type[Any]] = []
    while ready:
        child_name = ready.pop(0)
        ordered.append(by_table[child_name])
        for parent_name in sorted(dependencies[child_name]):
            indegree[parent_name] -= 1
            if indegree[parent_name] == 0:
                ready.append(parent_name)
                ready.sort()
    if len(ordered) != len(by_table):
        blocked = sorted((name for name, degree in indegree.items() if degree > 0))
        raise RuntimeError(f"tenant purge model graph contains a cycle: {blocked}")
    return ordered


@dataclass(frozen=True)
class _WorkspaceErasureArtifacts:
    """Identifiers needed to remove owned files after the DB commit succeeds."""

    writer_ids: tuple[int, ...]
    template_ids: tuple[int, ...]
    figure_ids: tuple[int, ...]
    datasets: tuple[tuple[int, str], ...]
    interview_ids: tuple[int, ...]
    document_checksums: frozenset[str]
    removable_checksums: tuple[str, ...] = ()


def _capture_workspace_erasure_artifacts(
    session: Session, org_id: int
) -> _WorkspaceErasureArtifacts:
    return _WorkspaceErasureArtifacts(
        writer_ids=tuple(
            session.scalars(
                select(WriterDocumentRow.id).where(WriterDocumentRow.org_id == org_id)
            ).all()
        ),
        template_ids=tuple(
            session.scalars(
                select(WriterTemplateRow.id).where(WriterTemplateRow.org_id == org_id)
            ).all()
        ),
        figure_ids=tuple(
            session.scalars(select(FigureRow.id).where(FigureRow.org_id == org_id)).all()
        ),
        datasets=tuple(
            (
                (dataset_id, filename)
                for dataset_id, filename in session.execute(
                    select(ResearchDatasetRow.id, ResearchDatasetRow.filename).where(
                        ResearchDatasetRow.org_id == org_id
                    )
                ).all()
            )
        ),
        interview_ids=tuple(
            session.scalars(select(InterviewRow.id).where(InterviewRow.org_id == org_id)).all()
        ),
        document_checksums=frozenset(
            checksum
            for checksum in session.scalars(
                select(DocumentRow.checksum).where(
                    DocumentRow.org_id == org_id, DocumentRow.checksum.is_not(None)
                )
            ).all()
            if checksum is not None
        ),
    )


def _cleanup_workspace_erasure_artifacts(
    artifacts: _WorkspaceErasureArtifacts, settings: Settings | None = None
) -> None:
    """Remove files captured before a committed workspace erasure."""
    settings = settings or get_settings()
    for writer_id in artifacts.writer_ids:
        (settings.data_dir / "writer" / f"{writer_id}.pdf").unlink(missing_ok=True)
        (settings.data_dir / "writer" / f"{writer_id}.synctex.gz").unlink(missing_ok=True)
        _remove_tree_missing_ok(settings.data_dir / "writer" / str(writer_id))
    for template_id in artifacts.template_ids:
        _remove_tree_missing_ok(settings.data_dir / "writer_templates" / str(template_id))
    for figure_id in artifacts.figure_ids:
        (settings.data_dir / "figures" / f"{figure_id}.png").unlink(missing_ok=True)
        (settings.data_dir / "figures" / f"{figure_id}-input.png").unlink(missing_ok=True)
    for dataset_id, filename in artifacts.datasets:
        (settings.data_dir / "datasets" / f"{dataset_id}-{Path(filename).name}").unlink(
            missing_ok=True
        )
        _remove_tree_missing_ok(settings.data_dir / "datasets" / "versions" / str(dataset_id))
    for interview_id in artifacts.interview_ids:
        _remove_tree_missing_ok(settings.data_dir / "interviews" / str(interview_id))
    _cleanup_document_checksums(artifacts.removable_checksums, settings)


_PRIVACY_EXPORT_SENSITIVE_COLUMN_FRAGMENTS = (
    "credential",
    "password",
    "recovery_hash",
    "secret",
    "storage_path",
    "token_hash",
)


_PRIVACY_EXPORT_SENSITIVE_NESTED_FRAGMENTS = (
    *_PRIVACY_EXPORT_SENSITIVE_COLUMN_FRAGMENTS,
    "access_key",
    "api_key",
    "authorization",
    "passcode",
    "token",
)


_PRIVACY_EXPORT_SENSITIVE_COLUMNS = {
    "background_jobs": {"lease_owner", "lease_token"},
    "run_shares": {"token"},
    "surveys": {"public_id"},
    "voice_invites": {"passcode", "public_id"},
    "voice_sessions": {"public_id"},
    "writer_comments": {"author_key"},
    "writer_shares": {"password_hash", "token"},
    "writer_template_shares": {"token"},
}


def _privacy_export_safe_value(value: Any) -> Any:
    """Convert one database value to JSON while removing nested secrets."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, dict):
        return {
            str(key): _privacy_export_safe_value(item)
            for key, item in value.items()
            if not any(
                fragment in str(key).lower()
                for fragment in _PRIVACY_EXPORT_SENSITIVE_NESTED_FRAGMENTS
            )
        }
    if isinstance(value, (list, tuple)):
        return [_privacy_export_safe_value(item) for item in value]
    return value


def _privacy_export_figure_config(value: Any) -> Any:
    """Remove creator-private repository bindings from workspace exports."""
    if not isinstance(value, dict):
        return value
    source = copy.deepcopy(value)
    repository = source.get("repository")
    if not isinstance(repository, dict) or repository.get("repository_access") != "private":
        return source
    source["repository"] = {
        key: repository[key]
        for key in (
            "repository_access",
            "diagram_kind",
            "verification_status",
            "spec_node_count",
            "spec_edge_count",
        )
        if key in repository
    }
    source.pop("repository_grounding", None)
    source.pop("repository_provenance", None)
    source.pop("repository_grounding_sha256", None)
    return source


def _privacy_export_row(row: Any, *, current_user_id: int) -> dict[str, Any]:
    """Serialize one ORM row without credentials or another member's identity."""
    exported: dict[str, Any] = {}
    table_name = row.__table__.name
    private_repository_figure = (
        table_name == "figures"
        and isinstance(getattr(row, "config", None), dict)
        and (
            (getattr(row, "config", {}).get("repository") or {}).get("repository_access")
            == "private"
        )
    )
    sensitive_columns = _PRIVACY_EXPORT_SENSITIVE_COLUMNS.get(table_name, set())
    for column in row.__table__.columns:
        name = column.name
        if name in sensitive_columns or any(
            fragment in name.lower() for fragment in _PRIVACY_EXPORT_SENSITIVE_COLUMN_FRAGMENTS
        ):
            continue
        value = getattr(row, name)
        if table_name == "figures" and name == "config":
            value = _privacy_export_figure_config(value)
        elif private_repository_figure and name == "repository_analysis_id":
            value = None
        elif (
            table_name == "writer_contributions"
            and name == "payload"
            and isinstance(value, dict)
            and (value.get("repository_access") == "private")
        ):
            value = {
                "repository_access": "private",
                "verification_status": str(value.get("verification_status") or "passed"),
            }
        points_to_user = any(
            foreign_key.target_fullname == "users.id" for foreign_key in column.foreign_keys
        )
        if points_to_user and value not in (None, current_user_id):
            value = None
        exported[name] = _privacy_export_safe_value(value)
    return exported


def _privacy_export_tables(
    session: Session, *, user: User
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Build the machine-readable, secret-free account/workspace snapshot."""
    tables: dict[str, list[dict[str, Any]]] = {
        "account": [_privacy_export_row(user, current_user_id=user.id)]
    }
    org = session.get(Org, user.org_id)
    if org is None:
        raise HTTPException(404, "workspace not found")
    private_runs = [
        run
        for run in session.scalars(select(Run).where(Run.org_id == user.org_id)).all()
        if _companion_paper_run_owner(run) is not None
    ]
    own_private_run_ids = {
        run.id for run in private_runs if _companion_paper_run_owner(run) == user.id
    }
    other_private_run_ids = {run.id for run in private_runs} - own_private_run_ids
    private_documents = session.scalars(
        select(DocumentRow).where(
            DocumentRow.org_id == user.org_id,
            DocumentRow.run_id.in_({run.id for run in private_runs}),
        )
    ).all()
    own_private_document_ids = {
        document.id for document in private_documents if document.run_id in own_private_run_ids
    }
    other_private_document_ids = {
        document.id for document in private_documents if document.run_id in other_private_run_ids
    }
    private_repository_turns = session.scalars(
        select(AgentTurnRow).where(
            AgentTurnRow.org_id == user.org_id,
            AgentTurnRow.resource_kind.in_(_CREATOR_PRIVATE_AGENT_TURN_KINDS),
        )
    ).all()
    other_private_repository_turn_ids = {
        turn.id for turn in private_repository_turns if turn.user_id != user.id
    }
    repository_analyses = session.scalars(
        select(RepositoryAnalysisRow).where(RepositoryAnalysisRow.org_id == user.org_id)
    ).all()
    own_repository_analyses = [row for row in repository_analyses if row.creator_user_id == user.id]
    other_repository_analyses = [
        row for row in repository_analyses if row.creator_user_id != user.id
    ]
    own_repository_analysis_id_strings = {str(row.id) for row in own_repository_analyses}
    own_repository_action_ids = {row.action_id for row in own_repository_analyses}
    other_repository_action_ids = {row.action_id for row in other_repository_analyses}
    if user.role == "owner":
        tables["workspace"] = [_privacy_export_row(org, current_user_id=user.id)]
    else:
        tables["workspace"] = [
            {
                "id": org.id,
                "name": org.name,
                "plan": org.plan,
                "created_at": org.created_at.isoformat(),
            }
        ]
    excluded_models = {AuthToken, User}
    for model in _TENANT_PURGE_MODELS:
        if model in excluded_models:
            continue
        if model in _PERSONAL_EXPORT_MODELS:
            owner_column = (
                KnowledgePageRow.creator_user_id
                if model is KnowledgePageRow
                else RepositoryConnectionRow.creator_user_id
                if model is RepositoryConnectionRow
                else RepositoryAnalysisRow.creator_user_id
                if model is RepositoryAnalysisRow
                else cast(Any, model).user_id
            )
            rows = session.scalars(select(model).where(owner_column == user.id)).all()
        elif user.role == "owner":
            rows = session.scalars(select(model).where(model.org_id == user.org_id)).all()
        else:
            user_columns = [
                column
                for column in model.__table__.columns
                if any(
                    foreign_key.target_fullname == "users.id" for foreign_key in column.foreign_keys
                )
            ]
            personal_conditions: list[Any] = [
                getattr(model, column.name) == user.id for column in user_columns
            ]
            run_columns = [
                column
                for column in model.__table__.columns
                if any(
                    foreign_key.target_fullname == "runs.id" for foreign_key in column.foreign_keys
                )
            ]
            document_columns = [
                column
                for column in model.__table__.columns
                if any(
                    foreign_key.target_fullname == "documents.id"
                    for foreign_key in column.foreign_keys
                )
            ]
            if model is Run and own_private_run_ids:
                personal_conditions.append(Run.id.in_(own_private_run_ids))
            for column in run_columns:
                if own_private_run_ids:
                    personal_conditions.append(getattr(model, column.name).in_(own_private_run_ids))
            for column in document_columns:
                if own_private_document_ids:
                    personal_conditions.append(
                        getattr(model, column.name).in_(own_private_document_ids)
                    )
            if not personal_conditions:
                continue
            rows = session.scalars(
                select(model).where(model.org_id == user.org_id, or_(*personal_conditions))
            ).all()
        if model is AgentTurnRow:
            rows = [
                row
                for row in rows
                if getattr(row, "resource_kind", "") not in _CREATOR_PRIVATE_AGENT_TURN_KINDS
                or getattr(row, "user_id", None) == user.id
            ]
        elif model is AgentEventRow and other_private_repository_turn_ids:
            rows = [
                row
                for row in rows
                if getattr(row, "turn_id", None) not in other_private_repository_turn_ids
            ]
        elif model is BackgroundJobRow:
            rows = [
                row
                for row in rows
                if not (
                    getattr(row, "task", "") == "_execute_repository_analysis"
                    and (
                        not any(
                            str(argument) in own_repository_analysis_id_strings
                            for argument in list(getattr(row, "args", None) or [])[:1]
                        )
                    )
                )
            ]
        elif model in {CapacityReservationRow, LLMCallRow, ProviderCostRow}:
            rows = [
                row
                for row in rows
                if not (
                    getattr(row, "action_id", "") in other_repository_action_ids
                    or (
                        getattr(row, "resource_type", "") == "repository_analysis"
                        and (
                            str(getattr(row, "resource_id", ""))
                            not in own_repository_analysis_id_strings
                            or getattr(row, "action_id", "") not in own_repository_action_ids
                        )
                    )
                )
            ]
        if other_private_run_ids:
            if model is Run:
                rows = [
                    row for row in rows if getattr(row, "id", None) not in other_private_run_ids
                ]
            else:
                run_reference_names = {
                    column.name
                    for column in model.__table__.columns
                    if any(
                        foreign_key.target_fullname == "runs.id"
                        for foreign_key in column.foreign_keys
                    )
                }
                rows = [
                    row
                    for row in rows
                    if all(
                        getattr(row, name, None) not in other_private_run_ids
                        for name in run_reference_names
                    )
                ]
        if other_private_document_ids:
            document_reference_names = {
                column.name
                for column in model.__table__.columns
                if any(
                    foreign_key.target_fullname == "documents.id"
                    for foreign_key in column.foreign_keys
                )
            }
            rows = [
                row
                for row in rows
                if all(
                    getattr(row, name, None) not in other_private_document_ids
                    for name in document_reference_names
                )
            ]
        if rows:
            tables[model.__tablename__] = [
                _privacy_export_row(row, current_user_id=user.id) for row in rows
            ]
    received_library_grants = session.scalars(
        select(LibraryAccessGrantRow).where(LibraryAccessGrantRow.grantee_user_id == user.id)
    ).all()
    if received_library_grants:
        table_name = LibraryAccessGrantRow.__tablename__
        exported_ids = {row.get("id") for row in tables.get(table_name, [])}
        tables.setdefault(table_name, []).extend(
            _privacy_export_row(row, current_user_id=user.id)
            for row in received_library_grants
            if row.id not in exported_ids
        )
    work_ids: set[str] = set()
    for model in (SourceRecordRow, DocumentRow, ScreeningDecisionRow, ExtractionRow):
        if model.__tablename__ not in tables:
            continue
        work_ids.update(
            str(row["work_id"]) for row in tables[model.__tablename__] if row.get("work_id")
        )
    if work_ids:
        works = session.scalars(select(WorkRow).where(WorkRow.id.in_(work_ids))).all()
        tables[WorkRow.__tablename__] = [
            _privacy_export_row(row, current_user_id=user.id) for row in works
        ]
    inventory = {
        "scope": "workspace" if user.role == "owner" else "personal",
        "tables": {name: len(rows) for name, rows in sorted(tables.items())},
        "excluded": [
            "password hashes",
            "session and API-key hashes",
            "MFA secrets and recovery hashes",
            "connector and webhook credentials",
            "share and invitation capabilities",
            "internal storage paths",
            "other workspace members' account profiles",
        ],
    }
    return (tables, inventory)


def _privacy_export_artifacts(
    session: Session,
    *,
    org_id: int,
    user_id: int,
    settings: Settings,
    unavailable: list[dict[str, str]] | None = None,
) -> list[tuple[Path, str]]:
    """Return owner-controlled files using stable, non-host archive names."""
    artifacts: list[tuple[Path, str]] = []
    allowed_roots = (settings.data_dir.resolve(), settings.documents_dir.resolve())

    def add_file(path: Path, archive_name: str) -> None:
        if not path.is_file():
            if unavailable is not None:
                unavailable.append({"archive_path": archive_name, "reason": "not present"})
            return
        resolved = path.resolve()
        if not any(resolved.is_relative_to(root) for root in allowed_roots):
            if unavailable is not None:
                unavailable.append(
                    {"archive_path": archive_name, "reason": "outside managed storage"}
                )
            logging.getLogger(__name__).warning(
                "privacy export skipped artifact outside managed storage: %s", path
            )
            return
        artifacts.append((resolved, archive_name))

    def add_tree(path: Path, archive_root: str) -> None:
        if not path.is_dir():
            if unavailable is not None:
                unavailable.append(
                    {"archive_path": archive_root, "reason": "directory not present"}
                )
            return
        for candidate in sorted(item for item in path.rglob("*") if item.is_file()):
            add_file(candidate, f"{archive_root}/{candidate.relative_to(path)}")

    writer_ids = session.scalars(
        select(WriterDocumentRow.id).where(WriterDocumentRow.org_id == org_id)
    ).all()
    for writer_id in writer_ids:
        add_file(
            settings.data_dir / "writer" / f"{writer_id}.pdf",
            f"files/manuscripts/{writer_id}/compiled.pdf",
        )
        add_file(
            settings.data_dir / "writer" / f"{writer_id}.synctex.gz",
            f"files/manuscripts/{writer_id}/compiled.synctex.gz",
        )
        add_tree(
            settings.data_dir / "writer" / str(writer_id),
            f"files/manuscripts/{writer_id}/project",
        )
    template_ids = session.scalars(
        select(WriterTemplateRow.id).where(WriterTemplateRow.org_id == org_id)
    ).all()
    for template_id in template_ids:
        add_tree(
            settings.data_dir / "writer_templates" / str(template_id),
            f"files/templates/{template_id}",
        )
    figure_ids = session.scalars(select(FigureRow.id).where(FigureRow.org_id == org_id)).all()
    for figure_id in figure_ids:
        add_file(
            settings.data_dir / "figures" / f"{figure_id}.png",
            f"files/figures/{figure_id}.png",
        )
        add_file(
            settings.data_dir / "figures" / f"{figure_id}-input.png",
            f"files/figures/{figure_id}-input.png",
        )
    datasets = session.execute(
        select(ResearchDatasetRow.id, ResearchDatasetRow.filename).where(
            ResearchDatasetRow.org_id == org_id
        )
    ).all()
    for dataset_id, filename in datasets:
        add_file(
            settings.data_dir / "datasets" / f"{dataset_id}-{Path(filename).name}",
            f"files/datasets/{dataset_id}/{Path(filename).name}",
        )
        add_tree(
            settings.data_dir / "datasets" / "versions" / str(dataset_id),
            f"files/datasets/{dataset_id}/versions",
        )
    interview_ids = session.scalars(
        select(InterviewRow.id).where(InterviewRow.org_id == org_id)
    ).all()
    for interview_id in interview_ids:
        add_tree(
            settings.data_dir / "interviews" / str(interview_id),
            f"files/interviews/{interview_id}",
        )
    documents = session.scalars(select(DocumentRow).where(DocumentRow.org_id == org_id)).all()
    for document in documents:
        if document.run_id is not None:
            run = session.get(Run, document.run_id)
            if run is None or not _run_visible_to_user(run, user_id):
                continue
        document_id = document.id
        checksum = document.checksum
        storage_path = document.storage_path
        if storage_path:
            add_file(Path(storage_path), f"files/library/{document_id}/document.pdf")
        if checksum:
            add_file(
                settings.documents_dir / "text" / f"{checksum}.txt",
                f"files/library/{document_id}/extracted.txt",
            )
            add_tree(
                settings.documents_dir / "translations" / checksum[:2] / checksum,
                f"files/library/{document_id}/translations",
            )
    return artifacts


def _privacy_export_stream(file: Any) -> Iterator[bytes]:
    """Stream and close a spooled archive even when the client disconnects."""
    try:
        while chunk := file.read(1024 * 1024):
            yield chunk
    finally:
        file.close()


def _purge_org(session: Session, org_id: int) -> None:
    """Delete a workspace and EVERY tenant-scoped row it owns, in FK-safe
    order (rows referencing runs first, then runs, then the rest). Shared
    works stay — they are global records, not tenant data. Unlike a single
    run deletion, this drops the org's LLM-call and credit rows too: the
    workspace is gone, so there is no local usage history to keep. Used by owner
    self-deletion and operator-initiated account removal."""
    org_user_ids = select(User.id).where(User.org_id == org_id)
    session.execute(
        delete(LibraryAccessGrantRow).where(LibraryAccessGrantRow.grantee_user_id.in_(org_user_ids))
    )
    org_run_ids = select(Run.id).where(Run.org_id == org_id)
    session.execute(delete(CreditEventRow).where(CreditEventRow.run_id.in_(org_run_ids)))
    for model in _tenant_purge_order():
        session.execute(delete(model).where(model.org_id == org_id))
    org = session.get(Org, org_id)
    if org is not None:
        session.delete(org)


def _record_and_purge_workspace(
    session: Session, org_id: int, *, reason: str
) -> _WorkspaceErasureArtifacts:
    """Journal an erasure durably, then purge its active database records."""
    user = session.scalar(
        select(User).where(User.org_id == org_id).order_by((User.role == "owner").desc(), User.id)
    )
    if user is None:
        raise ErasureLedgerError(f"workspace {org_id} has no identity anchor")
    append_event(
        get_settings(),
        subject="workspace",
        reason=reason,
        email=user.email,
        org_id=org_id,
        user_id=user.id,
    )
    return _purge_workspace_database(session, org_id)


def _purge_workspace_database(session: Session, org_id: int) -> _WorkspaceErasureArtifacts:
    """Purge one workspace after its journal entry has already been verified."""
    artifacts = _capture_workspace_erasure_artifacts(session, org_id)
    _purge_org(session, org_id)
    session.flush()
    removable = tuple(
        checksum
        for checksum in artifacts.document_checksums
        if not session.scalar(
            select(func.count()).select_from(DocumentRow).where(DocumentRow.checksum == checksum)
        )
    )
    return _WorkspaceErasureArtifacts(
        writer_ids=artifacts.writer_ids,
        template_ids=artifacts.template_ids,
        figure_ids=artifacts.figure_ids,
        datasets=artifacts.datasets,
        interview_ids=artifacts.interview_ids,
        document_checksums=artifacts.document_checksums,
        removable_checksums=removable,
    )


def _record_and_detach_member(session: Session, user: User, *, reason: str) -> set[str]:
    """Journal and remove one member while preserving workspace research."""
    append_event(
        get_settings(),
        subject="member",
        reason=reason,
        email=user.email,
        org_id=user.org_id,
        user_id=user.id,
    )
    removable_checksums = _detach_user_for_deletion(session, user.id)
    session.delete(user)
    session.flush()
    return removable_checksums


def _cleanup_expired_unverified_accounts(
    session: Session, artifact_cleanup: list[_WorkspaceErasureArtifacts] | None = None
) -> int:
    """Remove abandoned public signups after the stated seven-day window."""
    cutoff = datetime.now(UTC) - timedelta(days=7)
    rows = session.scalars(
        select(User).where(
            User.email_verified_at.is_(None),
            User.created_at <= cutoff,
            User.role == "owner",
        )
    ).all()
    removed = 0
    for row in rows:
        verified_users = int(
            session.scalar(
                select(func.count(User.id)).where(
                    User.org_id == row.org_id, User.email_verified_at.is_not(None)
                )
            )
            or 0
        )
        if verified_users == 0:
            artifacts = _record_and_purge_workspace(
                session, row.org_id, reason="unverified_signup_expired"
            )
            if artifact_cleanup is not None:
                artifact_cleanup.append(artifacts)
            removed += 1
    return removed


class AccountDelete(BaseModel):
    password: str = Field(max_length=200)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the privacy routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/auth/account/export")
    def export_account_data(
        body: AccountDelete, ctx: AuthContext = Depends(require_session)
    ) -> StreamingResponse:
        """Download a secret-free JSON and file archive after reauthentication.

        Owners receive the workspace they control. Members receive only rows
        directly linked to their user identity. Authentication artifacts,
        credentials, capability hashes, internal paths and another member's
        account profile are excluded by construction.
        """
        settings = get_settings()
        with db_session() as session:
            user = session.get(User, ctx.user_id)
            if user is None or not verify_password(body.password, user.password_hash):
                raise HTTPException(403, "That password is not correct.")
            tables, inventory = _privacy_export_tables(session, user=user)
            unavailable: list[dict[str, str]] = []
            artifacts = (
                _privacy_export_artifacts(
                    session,
                    org_id=user.org_id,
                    user_id=user.id,
                    settings=settings,
                    unavailable=unavailable,
                )
                if user.role == "owner"
                else []
            )
        # The streaming response owns this handle beyond the current stack frame.
        archive = tempfile.SpooledTemporaryFile(  # noqa: SIM115
            max_size=16 * 1024 * 1024, mode="w+b"
        )
        with zipfile.ZipFile(archive, mode="w", compression=zipfile.ZIP_DEFLATED) as bundle:
            manifest = {
                "format": "sixsentences-account-export-v1",
                "generated_at": datetime.now(UTC).isoformat(),
                "scope": inventory["scope"],
                "inventory": inventory,
                "file_count": len(artifacts),
                "unavailable_artifacts": unavailable,
                "unavailable_artifacts_note": "Not every optional or derived artifact is expected to exist. This inventory lists absent candidates rather than silently implying completeness.",
                "schema_file": "schema.json",
            }
            bundle.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
            )
            bundle.writestr(
                "schema.json",
                json.dumps(export_schema(tables), ensure_ascii=False, indent=2),
            )
            bundle.writestr(
                "README.txt",
                "SixSentences workspace export\n\nRead manifest.json for scope, generation time and unavailable artifacts.\nschema.json describes UTF-8 JSON tables, fields and retained relationship IDs.\nfiles/ holds available originals and generated artifacts, grouped by record ID.\nSecrets, restricted third-party data and members' private data are excluded.\nExport is not cancellation or erasure. Contact your workspace operator for import assistance.\n",
            )
            for table_name, rows in sorted(tables.items()):
                bundle.writestr(
                    f"data/{table_name}.json",
                    json.dumps(rows, ensure_ascii=False, indent=2, sort_keys=True),
                )
            written_names: set[str] = set()
            for source, archive_name in artifacts:
                if archive_name in written_names:
                    continue
                bundle.write(source, archive_name)
                written_names.add(archive_name)
        archive.seek(0)
        filename = f"sixsentences-export-{datetime.now(UTC).date().isoformat()}.zip"
        return StreamingResponse(
            _privacy_export_stream(archive),
            media_type="application/zip",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.delete("/auth/account")
    def delete_account(
        body: AccountDelete, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Delete the caller or, for an owner, their complete workspace."""
        member_removable_checksums: set[str] | None = None
        artifacts: _WorkspaceErasureArtifacts | None = None
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            org = (
                session.scalar(select(Org).where(Org.id == ctx.org_id).with_for_update())
                if ctx.role == "owner"
                else None
            )
            user = session.get(User, ctx.user_id)
            if user is None or not verify_password(body.password, user.password_hash):
                raise HTTPException(403, "That password is not correct.")
            try:
                if ctx.role == "owner":
                    if org is None:
                        raise HTTPException(404, "workspace not found")
                    artifacts = _record_and_purge_workspace(
                        session, ctx.org_id, reason="account_request"
                    )
                else:
                    member_removable_checksums = _record_and_detach_member(
                        session, user, reason="account_request"
                    )
            except ErasureLedgerError as exc:
                logging.getLogger(__name__).exception("account erasure journal failed")
                raise HTTPException(
                    503,
                    "Account deletion is temporarily unavailable. No data was removed.",
                ) from exc
        if member_removable_checksums is not None:
            _cleanup_document_checksums(member_removable_checksums)
            return {"deleted": "account"}
        assert artifacts is not None
        try:
            _cleanup_workspace_erasure_artifacts(artifacts)
        except OSError as exc:
            logging.getLogger(__name__).exception(
                "workspace %s database erasure completed but file cleanup failed",
                ctx.org_id,
            )
            raise HTTPException(
                500,
                "The account was removed, but storage cleanup needs operator attention.",
            ) from exc
        return {"deleted": "workspace", "storage_cleanup": "complete"}

    return router

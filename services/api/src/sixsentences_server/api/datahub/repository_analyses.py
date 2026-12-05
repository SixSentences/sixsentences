"""Data Hub service: repository analyses routes (7 operations under /repository-analyses)."""

import hashlib
import json
import logging
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, cast

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only

from sixsentences_server.agent.ledger import (
    agent_turn_action_id,
    agent_turn_cancelled,
    current_agent_turn_row_id,
    fence_agent_turn,
)
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.datahub.helpers import (
    _owned_repository_analysis,
    _owned_repository_connection,
    _private_downstream_repository_values,
)
from sixsentences_server.api.shared.agent_turns import _specialist_chat_sync
from sixsentences_server.api.shared.auth import require_session
from sixsentences_server.api.shared.documents import _capture_transaction_lock
from sixsentences_server.api.shared.entitlements import _http_402, _require_capability
from sixsentences_server.api.shared.http import _log_identifier
from sixsentences_server.api.shared.models import _resolve_chat_model_for, _scoped_action_pool
from sixsentences_server.api.shared.projects import _owned_project
from sixsentences_server.api.shared.runs import _cancel_repository_manuscript_turns
from sixsentences_server.api.shared.writer import (
    _owned_writer_doc,
    _repository_writer_compile_snapshot,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    AgentTurnRow,
    FigureRow,
    Org,
    Project,
    RepositoryAnalysisRow,
    RepositoryConnectionRow,
    WriterContributionRow,
    WriterDocumentRow,
    WriterMessageRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    begin_ai_action,
    check_can_ask,
    finish_ai_action,
    plan_for_org,
    question_cost,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.documents.translation import latex_escape
from sixsentences_server.figures.limits import FIGURE_PROMPT_MAX_CHARACTERS
from sixsentences_server.jobs import cancel_repository_analysis_jobs, enqueue_job
from sixsentences_server.llm.base import LLMCancelledError, LLMConfigError
from sixsentences_server.llm.models import AUTO_ID
from sixsentences_server.repositories.ingest import (
    RepositoryIngestError,
    normalize_ref,
    normalize_subpath,
    parse_public_github_repository,
)
from sixsentences_server.repositories.prose import (
    RepositoryProseResult,
    generate_repository_manuscript_prose,
    materialize_repository_manuscript_prose,
)
from sixsentences_server.repositories.schemas import (
    RepositoryCoverage,
    grounding_sha256,
    validated_provenance_snapshot,
    validated_renderer_context,
)
from sixsentences_server.writer.service import compile_document


class RepositoryAnalysisCreate(BaseModel):
    """Consent-gated analysis request for one GitHub repository root.

    ``rights_confirmed`` confirms authorization to analyze the repository and
    transmit the bounded, screened main Visual Brief with provider-local opaque
    graph aliases, server taxonomy, topology and metrics to the configured AI
    provider. Raw repository evidence and code are never transmitted. Public
    visibility is not interpreted as a license grant.
    """

    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=100)
    repository_url: str = Field(min_length=20, max_length=500)
    ref: str | None = Field(default=None, max_length=200)
    subpath: str | None = Field(default=None, max_length=500)
    goal: str = Field(min_length=3, max_length=FIGURE_PROMPT_MAX_CHARACTERS)
    diagram_kind: Literal["architecture", "flow", "deployment", "module"]
    language: Literal["en", "de"] = "en"
    project_id: int | None = Field(default=None, ge=1)
    repository_connection_id: str | None = Field(default=None, min_length=1, max_length=16)
    rights_confirmed: Literal[True]


class RepositoryManuscriptPreviewCreate(BaseModel):
    """Explicitly consented prose selection over a safe repository DTO."""

    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=8, max_length=64, pattern="^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
    kind: Literal["caption", "description", "section"]
    language: Literal["en", "de"]
    ai_generation_confirmed: Literal[True]


class RepositoryManuscriptProposalCreate(BaseModel):
    """Bind one stored preview to a revision-fenced Writer proposal."""

    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=8, max_length=64, pattern="^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
    preview_request_id: str = Field(
        min_length=8, max_length=64, pattern="^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$"
    )
    preview_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    writer_document_id: str = Field(min_length=1, max_length=40)
    expected_writer_revision: int = Field(ge=1)


def _repository_analysis_json(row: RepositoryAnalysisRow, *, full: bool = True) -> dict[str, Any]:
    metadata = dict(row.analysis_metadata or {})
    public_metadata: dict[str, Any] = {}
    for key in (
        "analysis_mode",
        "parser_ids",
        "parser_counts",
        "language_counts",
        "parser_mode_counts",
        "generic_file_count",
        "specific_file_count",
        "unsupported_file_count",
        "extracted_evidence_count",
        "persisted_evidence_count",
        "evidence_fact_limit_reached",
        "fact_extraction_complete",
        "adapter_skipped_resource_limit",
        "unresolved_submodule_count",
        "candidate_nodes_total",
        "candidate_nodes_retained",
        "candidate_nodes_omitted",
        "candidate_edges_total",
        "candidate_edges_retained",
        "candidate_edges_omitted",
    ):
        value = metadata.get(key)
        if isinstance(value, list):
            public_metadata[key] = [str(item)[:80] for item in value[:100]]
        elif isinstance(value, dict):
            public_metadata[key] = {
                str(item_key)[:80]: max(0, int(item_value))
                for item_key, item_value in list(value.items())[:100]
                if isinstance(item_value, int)
            }
        elif isinstance(value, (str, int, bool)):
            public_metadata[key] = value
    payload: dict[str, Any] = {
        "public_id": row.public_id,
        "project_id": row.project_id,
        "repository_access": row.repository_access,
        "repository_url": row.repository_url,
        "owner": row.owner,
        "name": row.name,
        "ref": row.ref,
        "subpath": row.subpath,
        "commit_sha": row.commit_sha,
        "status": row.status,
        "error": row.error,
        "error_code": row.error_code,
        "goal": row.goal,
        "diagram_kind": row.diagram_kind,
        "language": row.language,
        "coverage": dict(row.coverage or {}),
        "analysis_metadata": public_metadata,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }
    if full:
        payload["archive_sha256"] = row.archive_sha256
        payload["diagram_spec"] = dict(row.diagram_spec or {})
        payload["evidence"] = list(row.evidence or [])
    return payload


def _repository_preview_contract_hash(payload: Mapping[str, Any]) -> str:
    """Bind every server-owned fact that may later enter a manuscript."""
    raw_provenance = payload.get("provenance")
    provenance = raw_provenance if isinstance(raw_provenance, Mapping) else {}
    canonical = {
        "analysis_id": payload.get("analysis_id"),
        "analysis_updated_at": payload.get("analysis_updated_at"),
        "commit_sha": payload.get("commit_sha"),
        "grounding_sha256": payload.get("grounding_sha256"),
        "kind": payload.get("kind"),
        "language": payload.get("language"),
        "text": payload.get("text"),
        "claims": payload.get("claims"),
        "selected_node_ids": payload.get("selected_node_ids"),
        "selected_edge_ids": payload.get("selected_edge_ids"),
        "described_node_count": payload.get("described_node_count"),
        "spec_node_count": payload.get("spec_node_count"),
        "described_edge_count": payload.get("described_edge_count"),
        "spec_edge_count": payload.get("spec_edge_count"),
        "scope_note": payload.get("scope_note"),
        "repository_url": provenance.get("repository_url"),
        "subpath": provenance.get("subpath"),
        "consent": payload.get("consent"),
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()


def _repository_proposal_request_fingerprint(
    analysis_id: str, body: RepositoryManuscriptProposalCreate
) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "analysis_id": analysis_id,
                **body.model_dump(mode="json", exclude={"request_id"}),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()


def _repository_proposal_receipt_replay(
    session: Session,
    *,
    analysis_id: str,
    body: RepositoryManuscriptProposalCreate,
    document_id: int,
    org_id: int,
) -> dict[str, Any] | None:
    request_id_hash = hashlib.sha256(body.request_id.encode("utf-8")).hexdigest()
    receipt = session.scalar(
        select(WriterContributionRow)
        .where(
            WriterContributionRow.org_id == org_id,
            WriterContributionRow.kind == "repository_prose_proposal",
            or_(
                WriterContributionRow.payload["request_id"].as_string() == body.request_id,
                WriterContributionRow.payload["request_id_hash"].as_string() == request_id_hash,
            ),
        )
        .order_by(WriterContributionRow.id)
        .with_for_update()
    )
    if receipt is None:
        return None
    payload = dict(receipt.payload or {})
    expected_fingerprint = _repository_proposal_request_fingerprint(analysis_id, body)
    if payload.get("request_fingerprint") != expected_fingerprint:
        raise HTTPException(409, "this request_id is bound to another Writer proposal")
    message_id = payload.get("message_id")
    message = (
        session.get(WriterMessageRow, message_id)
        if isinstance(message_id, int) and (not isinstance(message_id, bool))
        else None
    )
    if (
        message is None
        or message.document_id != document_id
        or message.role != "assistant"
        or ((message.payload or {}).get("source_kind") != "repository_prose")
    ):
        raise HTTPException(409, "the stored repository Writer proposal is unavailable")
    response = payload.get("response")
    if not isinstance(response, Mapping) or response.get("message_id") != message.id:
        raise HTTPException(409, "the stored repository Writer proposal is invalid")
    if payload.get("repository_access") == "private":
        return {
            **dict(response),
            "request_id": body.request_id,
            "analysis_id": analysis_id,
            "repository_access": "private",
            "idempotent": True,
        }
    return {**dict(response), "idempotent": True}


def _repository_prose_cancelled(turn_row_id: int) -> bool:
    if not get_settings().repository_analysis_enabled:
        return True
    with db_session() as session:
        return agent_turn_cancelled(session, turn_row_id)


def _validated_repository_grounding(
    row: RepositoryAnalysisRow,
) -> tuple[dict[str, object], str, str]:
    if row.status != "ready" or not row.commit_sha:
        raise HTTPException(
            409,
            "repository analysis must be ready before generating manuscript prose",
        )
    try:
        grounding = validated_provenance_snapshot(
            dict(row.diagram_spec or {}), list(row.evidence or [])
        )
        downstream_spec, downstream_evidence = _private_downstream_repository_values(row)
        renderer_context = validated_renderer_context(
            downstream_spec,
            downstream_evidence,
            opaque_ids=row.repository_access == "private",
        )
        RepositoryCoverage.model_validate(dict(row.coverage or {}))
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            409, "repository analysis no longer has valid evidence-backed grounding"
        ) from exc
    return (grounding, grounding_sha256(grounding), renderer_context)


def _stored_repository_preview(
    session: Session,
    *,
    row: RepositoryAnalysisRow,
    body: RepositoryManuscriptProposalCreate,
    ctx: AuthContext,
    grounding_hash: str,
) -> tuple[dict[str, Any], RepositoryProseResult]:
    preview_turn = session.scalar(
        select(AgentTurnRow).where(
            AgentTurnRow.org_id == ctx.org_id,
            AgentTurnRow.user_id == ctx.user_id,
            AgentTurnRow.resource_kind == "repository-prose",
            AgentTurnRow.resource_id == row.public_id,
            AgentTurnRow.turn_id == body.preview_request_id,
            AgentTurnRow.status == "completed",
        )
    )
    if preview_turn is None:
        raise HTTPException(409, "the completed repository prose preview is unavailable")
    preview = dict(preview_turn.result or {})
    if (
        preview.get("analysis_id") != row.public_id
        or preview.get("commit_sha") != row.commit_sha
        or preview.get("grounding_sha256") != grounding_hash
        or (preview.get("preview_sha256") != body.preview_sha256)
        or (_repository_preview_contract_hash(preview) != body.preview_sha256)
    ):
        raise HTTPException(409, "the repository prose preview no longer matches its source")
    try:
        generated = RepositoryProseResult.model_validate(
            {key: preview[key] for key in RepositoryProseResult.model_fields}
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(409, "the repository prose preview is invalid") from exc
    if generated.text != " ".join(claim.text for claim in generated.claims):
        raise HTTPException(409, "the repository prose claims no longer match the preview")
    preview_kind = preview.get("kind")
    preview_language = preview.get("language")
    if preview_kind not in {
        "caption",
        "description",
        "section",
    } or preview_language not in {"en", "de"}:
        raise HTTPException(409, "the repository prose preview is invalid")
    try:
        downstream_spec, downstream_evidence = _private_downstream_repository_values(row)
        rematerialized = materialize_repository_manuscript_prose(
            spec_value=downstream_spec,
            evidence_value=downstream_evidence,
            coverage_value=dict(row.coverage or {}),
            prose_kind=cast(Any, preview_kind),
            language=cast(Any, preview_language),
            selected_node_ids=generated.selected_node_ids,
            selected_edge_ids=generated.selected_edge_ids,
            analysis_metadata=dict(row.analysis_metadata or {}),
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(409, "the repository prose preview lost claim grounding") from exc
    if rematerialized.model_dump(mode="json") != generated.model_dump(mode="json"):
        raise HTTPException(409, "the repository prose preview lost claim grounding")
    return (preview, generated)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the repository analyses routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/repository-analyses", status_code=202)
    def create_repository_analysis(
        body: RepositoryAnalysisCreate,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Analyze an authorized GitHub snapshot without executing it.

        The confirmation covers analysis and transmission of the bounded,
        screened goal with opaque graph metadata, plus screened display labels
        during optional figure styling. Raw repository evidence and code are
        not transmitted. The confirmation does not assert or infer a
        repository license from public visibility.
        """
        from sixsentences_server.api.datahub.jobs import _execute_repository_analysis

        if not get_settings().repository_analysis_enabled:
            raise HTTPException(
                409,
                {
                    "code": "repository_analysis_disabled",
                    "message": "Repository analysis is temporarily disabled by the operator.",
                },
            )
        try:
            repository = parse_public_github_repository(body.repository_url)
            requested_ref = normalize_ref(body.ref)
            subpath = normalize_subpath(body.subpath)
        except RepositoryIngestError as exc:
            raise HTTPException(422, {"code": exc.code, "message": str(exc)}) from exc
        request_id = body.request_id.strip()
        goal = body.goal.strip()
        repository_connection_public_id = (body.repository_connection_id or "").strip()
        repository_access = "private" if repository_connection_public_id else "public"
        if not request_id or len(goal) < 3:
            raise HTTPException(422, "request_id and goal cannot be blank")
        fingerprint_payload = {
            "repository_url": repository.canonical_url,
            "ref": requested_ref,
            "subpath": subpath,
            "goal": goal,
            "diagram_kind": body.diagram_kind,
            "language": body.language,
            "project_id": body.project_id,
            "repository_connection_id": repository_connection_public_id or None,
            "repository_access": repository_access,
            "rights_confirmed": True,
        }
        fingerprint = hashlib.sha256(
            json.dumps(
                fingerprint_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            existing = session.scalar(
                select(RepositoryAnalysisRow).where(
                    RepositoryAnalysisRow.org_id == ctx.org_id,
                    RepositoryAnalysisRow.creator_user_id == ctx.user_id,
                    RepositoryAnalysisRow.client_request_id == request_id,
                )
            )
            if existing is not None:
                if existing.request_fingerprint != fingerprint:
                    raise HTTPException(
                        409,
                        {
                            "code": "repository_request_id_conflict",
                            "message": "This request_id is already bound to another analysis.",
                        },
                    )
                return _repository_analysis_json(existing)
            project: Project | None = None
            if body.project_id is not None:
                project = _owned_project(session, body.project_id, ctx, lock=True)
            repository_connection: RepositoryConnectionRow | None = None
            if repository_connection_public_id:
                _capture_transaction_lock(
                    session, ctx.org_id, f"repository-connection-user:{ctx.user_id}"
                )
                repository_connection = _owned_repository_connection(
                    session, repository_connection_public_id, ctx, lock=True
                )
                if (
                    repository_connection.repository_url.casefold()
                    != repository.canonical_url.casefold()
                ):
                    raise HTTPException(
                        422,
                        {
                            "code": "repository_connection_mismatch",
                            "message": "The selected connection belongs to another repository.",
                        },
                    )
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            plan = plan_for_org(org)
            base_credits = max(
                1,
                question_cost(1, plan=plan, input_chars=len(goal), context_size=0) * 2,
            )
            now = datetime.now(UTC)
            row = RepositoryAnalysisRow(
                org_id=ctx.org_id,
                creator_user_id=ctx.user_id,
                project_id=project.id if project is not None else None,
                repository_connection_id=repository_connection.id
                if repository_connection is not None
                else None,
                repository_access=repository_access,
                client_request_id=request_id,
                request_fingerprint=fingerprint,
                repository_url=repository.canonical_url,
                owner=repository.owner,
                name=repository.name,
                ref=requested_ref,
                subpath=subpath,
                goal=goal,
                diagram_kind=body.diagram_kind,
                language=body.language,
                rights_confirmed=True,
                rights_confirmed_at=now,
                status="queued",
                action_id=secrets.token_urlsafe(18),
                base_credits=base_credits,
            )
            try:
                with session.begin_nested():
                    session.add(row)
                    session.flush()
            except IntegrityError as exc:
                existing = session.scalar(
                    select(RepositoryAnalysisRow).where(
                        RepositoryAnalysisRow.org_id == ctx.org_id,
                        RepositoryAnalysisRow.creator_user_id == ctx.user_id,
                        RepositoryAnalysisRow.client_request_id == request_id,
                    )
                )
                if existing is None:
                    raise
                if existing.request_fingerprint != fingerprint:
                    raise HTTPException(
                        409,
                        {
                            "code": "repository_request_id_conflict",
                            "message": "This request_id is already bound to another analysis.",
                        },
                    ) from exc
                return _repository_analysis_json(existing)
            try:
                begin_ai_action(
                    session,
                    org,
                    action="repository_analysis",
                    resource_type="repository_analysis",
                    resource_id=row.id,
                    action_id=row.action_id,
                    reserve_credits=base_credits,
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            enqueue_job(
                background,
                _execute_repository_analysis,
                row.id,
                session=session,
                timeout_seconds=3600,
                max_attempts=2,
                queue_org_id=ctx.org_id,
            )
            return _repository_analysis_json(row)

    @router.get("/repository-analyses")
    def list_repository_analyses(
        project_id: int | None = Query(default=None, ge=1),
        ctx: AuthContext = Depends(require_session),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            statement = (
                select(RepositoryAnalysisRow)
                .where(
                    RepositoryAnalysisRow.org_id == ctx.org_id,
                    RepositoryAnalysisRow.creator_user_id == ctx.user_id,
                )
                .options(
                    load_only(
                        RepositoryAnalysisRow.public_id,
                        RepositoryAnalysisRow.project_id,
                        RepositoryAnalysisRow.repository_access,
                        RepositoryAnalysisRow.repository_url,
                        RepositoryAnalysisRow.owner,
                        RepositoryAnalysisRow.name,
                        RepositoryAnalysisRow.ref,
                        RepositoryAnalysisRow.subpath,
                        RepositoryAnalysisRow.commit_sha,
                        RepositoryAnalysisRow.status,
                        RepositoryAnalysisRow.error,
                        RepositoryAnalysisRow.error_code,
                        RepositoryAnalysisRow.goal,
                        RepositoryAnalysisRow.diagram_kind,
                        RepositoryAnalysisRow.language,
                        RepositoryAnalysisRow.coverage,
                        RepositoryAnalysisRow.analysis_metadata,
                        RepositoryAnalysisRow.created_at,
                        RepositoryAnalysisRow.updated_at,
                    )
                )
            )
            if project_id is not None:
                _owned_project(session, project_id, ctx)
                statement = statement.where(RepositoryAnalysisRow.project_id == project_id)
            rows = session.scalars(
                statement.order_by(
                    RepositoryAnalysisRow.created_at.desc(),
                    RepositoryAnalysisRow.id.desc(),
                ).limit(100)
            ).all()
            return [_repository_analysis_json(row, full=False) for row in rows]

    @router.get("/repository-analyses/{analysis_id}")
    def get_repository_analysis(
        analysis_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            return _repository_analysis_json(_owned_repository_analysis(session, analysis_id, ctx))

    @router.post("/repository-analyses/{analysis_id}/manuscript/preview")
    def create_repository_manuscript_preview(
        analysis_id: str,
        body: RepositoryManuscriptPreviewCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Generate bounded prose without changing any manuscript.

        The explicit confirmation is purpose-specific: the provider receives
        only a revalidated, secret-screened topology DTO and may select/order
        canonical IDs. All visible claims are materialized locally.
        """
        if not get_settings().repository_analysis_enabled:
            raise HTTPException(
                409,
                {
                    "code": "repository_analysis_disabled",
                    "message": "Repository analysis is temporarily disabled by the operator.",
                },
            )
        if current_agent_turn_row_id() is None:
            return _specialist_chat_sync(
                kind="repository-prose",
                resource_id=analysis_id,
                org_id=ctx.org_id,
                user_id=ctx.user_id,
                turn_id=body.request_id,
                request_payload=body.model_dump(mode="json", exclude={"request_id"}),
                worker=lambda: create_repository_manuscript_preview(analysis_id, body, ctx),
                authorize=lambda session: _owned_repository_analysis(session, analysis_id, ctx),
            )
        turn_row_id = current_agent_turn_row_id()
        assert turn_row_id is not None
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = _owned_repository_analysis(session, analysis_id, ctx)
            grounding, grounding_hash, renderer_context = _validated_repository_grounding(row)
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            chat_model = _resolve_chat_model_for(session, ctx, AUTO_ID)
            context_size = min(
                100,
                len(list((row.diagram_spec or {}).get("nodes") or []))
                + len(list((row.diagram_spec or {}).get("edges") or [])),
            )
            try:
                plan = check_can_ask(
                    session,
                    org,
                    multiplier=chat_model.multiplier,
                    input_chars=len(renderer_context),
                    context_size=context_size,
                )
                preview_credits = question_cost(
                    chat_model.multiplier,
                    plan=plan,
                    input_chars=len(renderer_context),
                    context_size=context_size,
                )
                action_row = begin_ai_action(
                    session,
                    org,
                    action="repository_manuscript_prose",
                    resource_type="repository_analysis",
                    resource_id=row.id,
                    action_id=agent_turn_action_id(ctx.org_id, body.request_id),
                    reserve_credits=preview_credits,
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            commit_sha = row.commit_sha
            analysis_updated_at = row.updated_at.isoformat()
            repository_url = row.repository_url
            repository_subpath = row.subpath or None
            coverage = dict(row.coverage or {})
            spec_value, evidence_value = _private_downstream_repository_values(row)
            analysis_metadata = dict(row.analysis_metadata or {})
            opaque_provider_ids = row.repository_access == "private"
            numeric_analysis_id = row.id
            action_id = action_row.action_id
        try:
            with db_session() as action_session:
                action_org = action_session.get(Org, ctx.org_id)
                assert action_org is not None
                with _scoped_action_pool(
                    action_session,
                    action_org,
                    action="repository_manuscript_prose",
                    resource_type="repository_analysis",
                    resource_id=numeric_analysis_id,
                    model_id=chat_model.id,
                    action_id=action_id,
                    reserve_credits=preview_credits,
                    force_isolated_usage=True,
                ) as pool:
                    pool.cancel_check = lambda: _repository_prose_cancelled(turn_row_id)
                    generated = generate_repository_manuscript_prose(
                        cast(Any, pool),
                        spec_value=spec_value,
                        evidence_value=evidence_value,
                        coverage_value=coverage,
                        prose_kind=body.kind,
                        language=body.language,
                        analysis_metadata=analysis_metadata,
                        opaque_provider_ids=opaque_provider_ids,
                    )
                    if _repository_prose_cancelled(turn_row_id):
                        raise LLMCancelledError("repository prose generation cancelled")
        except LLMCancelledError:
            raise
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        except LLMConfigError as exc:
            raise HTTPException(502, "repository prose generation is unavailable") from exc
        except ValueError as exc:
            raise HTTPException(
                502,
                "repository prose generation returned an invalid grounded selection",
            ) from exc
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "repository manuscript preview failed analysis=%s", _log_identifier(analysis_id)
            )
            raise HTTPException(502, "repository prose generation is unavailable") from exc
        with db_session() as session:
            fence_agent_turn(session)
            current = _owned_repository_analysis(session, analysis_id, ctx, lock=True)
            current_grounding, current_grounding_hash, _ = _validated_repository_grounding(current)
            if (
                current.commit_sha != commit_sha
                or current.updated_at.isoformat() != analysis_updated_at
                or current_grounding_hash != grounding_hash
                or (grounding_sha256(current_grounding) != grounding_sha256(grounding))
                or (not get_settings().repository_analysis_enabled)
            ):
                raise HTTPException(
                    409,
                    "repository grounding changed while manuscript prose was generated",
                )
        generated_at = datetime.now(UTC).isoformat()
        generated_payload = generated.model_dump(mode="json")
        response: dict[str, Any] = {
            "request_id": body.request_id,
            "analysis_id": analysis_id,
            "analysis_updated_at": analysis_updated_at,
            "commit_sha": commit_sha,
            "grounding_sha256": grounding_hash,
            "kind": body.kind,
            "language": body.language,
            **generated_payload,
            "provenance": {
                "grounding": "repository_spec",
                "repository_url": repository_url,
                "subpath": repository_subpath,
                "commit_sha": commit_sha,
                "grounding_sha256": grounding_hash,
                "evidence_ids": generated.evidence_ids,
                "coverage": coverage,
                "scope_note": generated.scope_note,
            },
            "consent": {
                "ai_generation_confirmed": True,
                "confirmed_at": generated_at,
                "purpose_version": "repository-manuscript-prose-v1",
            },
            "generated_at": generated_at,
        }
        response["preview_sha256"] = _repository_preview_contract_hash(response)
        return response

    @router.post("/repository-analyses/{analysis_id}/manuscript/proposals")
    def create_repository_manuscript_proposal(
        analysis_id: str,
        body: RepositoryManuscriptProposalCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Prepare a compile-verified Writer edit for explicit manual review."""
        if not get_settings().repository_analysis_enabled:
            raise HTTPException(
                409,
                {
                    "code": "repository_analysis_disabled",
                    "message": "Repository analysis is temporarily disabled by the operator.",
                },
            )
        if current_agent_turn_row_id() is None:
            with db_session() as replay_session:
                if replay_session.get_bind().dialect.name == "sqlite":
                    replay_session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                _owned_repository_analysis(replay_session, analysis_id, ctx)
                replay_doc = _owned_writer_doc(
                    replay_session, body.writer_document_id, ctx, minimum="editor"
                )
                replay_session.scalar(
                    select(WriterDocumentRow)
                    .where(WriterDocumentRow.id == replay_doc.id)
                    .with_for_update()
                )
                replay = _repository_proposal_receipt_replay(
                    replay_session,
                    analysis_id=analysis_id,
                    body=body,
                    document_id=replay_doc.id,
                    org_id=ctx.org_id,
                )
                if replay is not None:
                    return replay
            return _specialist_chat_sync(
                kind="repository-proposal",
                resource_id=analysis_id,
                org_id=ctx.org_id,
                user_id=ctx.user_id,
                turn_id=body.request_id,
                request_payload=body.model_dump(mode="json", exclude={"request_id"}),
                worker=lambda: create_repository_manuscript_proposal(analysis_id, body, ctx),
                authorize=lambda session: _owned_repository_analysis(session, analysis_id, ctx),
            )
        turn_row_id = current_agent_turn_row_id()
        assert turn_row_id is not None
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = _owned_repository_analysis(session, analysis_id, ctx, lock=True)
            _grounding, grounding_hash, _renderer_context = _validated_repository_grounding(row)
            preview, generated = _stored_repository_preview(
                session, row=row, body=body, ctx=ctx, grounding_hash=grounding_hash
            )
            if preview.get("kind") == "caption":
                raise HTTPException(409, "captions are copy-only in this version")
            doc = _owned_writer_doc(session, body.writer_document_id, ctx, minimum="editor")
            locked_doc = session.scalar(
                select(WriterDocumentRow)
                .where(WriterDocumentRow.id == doc.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            assert locked_doc is not None
            doc = locked_doc
            replay = _repository_proposal_receipt_replay(
                session,
                analysis_id=analysis_id,
                body=body,
                document_id=doc.id,
                org_id=ctx.org_id,
            )
            if replay is not None:
                return replay
            if doc.revision != body.expected_writer_revision:
                raise HTTPException(
                    409, "the manuscript changed after the insert target was selected"
                )
            project_files, bibliography, asset_files, compile_input_fingerprint = (
                _repository_writer_compile_snapshot(session, doc=doc, ctx=ctx)
            )
            main_source = project_files["main.tex"]
            anchor = "\\end{document}"
            if main_source.count(anchor) != 1:
                raise HTTPException(
                    409,
                    "the manuscript needs one unambiguous end-of-document insertion point",
                )
            escaped_text = latex_escape(generated.text)
            language = str(preview.get("language") or "en")
            kind = str(preview.get("kind") or "description")
            private_repository_source = row.repository_access == "private"
            if kind == "section":
                heading = (
                    "Repository-Architektur" if language == "de" else "Repository architecture"
                )
                wrapper = f"\\section{{{heading}}}\n{escaped_text}"
            else:
                heading = "Repository-Übersicht" if language == "de" else "Repository overview"
                wrapper = f"\\paragraph{{{heading}.}}\n{escaped_text}"
            provenance_comment = (
                "% sixsentences-repository-prose source=private verified=true"
                if private_repository_source
                else f"% sixsentences-repository-prose analysis={row.public_id} commit={row.commit_sha} grounding={grounding_hash} preview={body.preview_sha256}"
            )
            replacement = f"{provenance_comment}\n{wrapper}\n\n{anchor}"
            edit = {
                "path": "main.tex",
                "find": anchor,
                "replace": replacement,
                "applicable": True,
            }
            candidate = dict(project_files)
            candidate["main.tex"] = main_source.replace(anchor, replacement, 1)
            snapshot_analysis_updated_at = row.updated_at.isoformat()
            snapshot_commit_sha = row.commit_sha
            snapshot_generated = generated.model_dump(mode="json")
            snapshot_document_id = doc.id
            snapshot_repository_access = row.repository_access
        checked = compile_document(
            candidate["main.tex"],
            bibliography,
            command=get_settings().tectonic_cmd,
            files=asset_files,
            text_files={path: source for path, source in candidate.items() if path != "main.tex"},
            cancel_check=lambda: _repository_prose_cancelled(turn_row_id),
        )
        if not checked.ok:
            raise HTTPException(
                409,
                {
                    "code": "repository_prose_candidate_compile_failed",
                    "message": "The repository prose could not be inserted safely.",
                    "errors": checked.errors,
                },
            )
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = _owned_repository_analysis(session, analysis_id, ctx, lock=True)
            _grounding, current_grounding_hash, _renderer_context = _validated_repository_grounding(
                row
            )
            if (
                row.id is None
                or row.updated_at.isoformat() != snapshot_analysis_updated_at
                or row.commit_sha != snapshot_commit_sha
                or (row.repository_access != snapshot_repository_access)
                or (current_grounding_hash != grounding_hash)
            ):
                raise HTTPException(409, "the repository grounding changed during compilation")
            final_preview, final_generated = _stored_repository_preview(
                session,
                row=row,
                body=body,
                ctx=ctx,
                grounding_hash=current_grounding_hash,
            )
            if (
                final_preview.get("kind") == "caption"
                or final_generated.model_dump(mode="json") != snapshot_generated
            ):
                raise HTTPException(409, "the repository prose preview changed during compilation")
            doc = _owned_writer_doc(session, body.writer_document_id, ctx, minimum="editor")
            locked_doc = session.scalar(
                select(WriterDocumentRow)
                .where(WriterDocumentRow.id == doc.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            assert locked_doc is not None
            doc = locked_doc
            if doc.id != snapshot_document_id:
                raise HTTPException(409, "the repository Writer target changed")
            replay = _repository_proposal_receipt_replay(
                session,
                analysis_id=analysis_id,
                body=body,
                document_id=doc.id,
                org_id=ctx.org_id,
            )
            if replay is not None:
                return replay
            if doc.revision != body.expected_writer_revision:
                raise HTTPException(
                    409,
                    "the manuscript changed while the repository prose was compiled",
                )
            (
                _current_project_files,
                _current_bibliography,
                _current_asset_files,
                current_compile_input_fingerprint,
            ) = _repository_writer_compile_snapshot(session, doc=doc, ctx=ctx)
            if current_compile_input_fingerprint != compile_input_fingerprint:
                raise HTTPException(
                    409,
                    "the manuscript compile inputs changed while the proposal was prepared",
                )
            fence_agent_turn(session)
            if not get_settings().repository_analysis_enabled:
                raise HTTPException(409, "the manuscript or repository feature changed")
            verification = {
                "status": "passed",
                "errors": [],
                "log_tail": checked.log_tail[-1200:],
            }
            repository_prose_payload = (
                {
                    "repository_access": "private",
                    "verification_status": "evidence_backed",
                    "kind": kind,
                    "language": language,
                    "claims": [
                        {"text": claim.text, "support": claim.support}
                        for claim in final_generated.claims
                    ],
                    "described_node_count": final_generated.described_node_count,
                    "spec_node_count": final_generated.spec_node_count,
                    "described_edge_count": final_generated.described_edge_count,
                    "spec_edge_count": final_generated.spec_edge_count,
                    "scope_note": final_generated.scope_note,
                }
                if private_repository_source
                else {
                    "analysis_id": row.public_id,
                    "repository_access": "public",
                    "repository_url": row.repository_url,
                    "subpath": row.subpath or None,
                    "commit_sha": row.commit_sha,
                    "grounding_sha256": grounding_hash,
                    "preview_request_id": body.preview_request_id,
                    "preview_sha256": body.preview_sha256,
                    "compile_input_sha256": compile_input_fingerprint,
                    "kind": kind,
                    "language": language,
                    "claims": [claim.model_dump(mode="json") for claim in final_generated.claims],
                    "scope_note": final_generated.scope_note,
                }
            )
            message = WriterMessageRow(
                org_id=ctx.org_id,
                document_id=doc.id,
                role="assistant",
                content=final_generated.text,
                payload={
                    "edits": [edit],
                    "verification": verification,
                    "requires_manual_review": True,
                    "source_kind": "repository_prose",
                    "expected_writer_revision": body.expected_writer_revision,
                    "repository_prose": repository_prose_payload,
                },
            )
            session.add(message)
            session.flush()
            proposal_response = {
                "request_id": body.request_id,
                "analysis_id": row.public_id,
                "writer_document_id": doc.public_id,
                "expected_writer_revision": body.expected_writer_revision,
                "message_id": message.id,
                "edits": [edit],
                "verification": verification,
                "requires_manual_review": True,
                "idempotent": False,
                **(
                    {"repository_access": "private"}
                    if private_repository_source
                    else {"repository_access": "public"}
                ),
            }
            request_fingerprint = _repository_proposal_request_fingerprint(analysis_id, body)
            session.add(
                WriterContributionRow(
                    org_id=ctx.org_id,
                    document_id=doc.id,
                    kind="repository_prose_proposal",
                    payload={
                        "repository_access": "private",
                        "verification_status": "passed",
                        "request_id_hash": hashlib.sha256(
                            body.request_id.encode("utf-8")
                        ).hexdigest(),
                        "message_id": message.id,
                        "request_fingerprint": request_fingerprint,
                        "compile_input_sha256": compile_input_fingerprint,
                        "response": {
                            key: value
                            for key, value in proposal_response.items()
                            if key not in {"request_id", "analysis_id"}
                        },
                    }
                    if private_repository_source
                    else {
                        "request_id": body.request_id,
                        "message_id": message.id,
                        "analysis_id": row.public_id,
                        "commit_sha": row.commit_sha,
                        "grounding_sha256": grounding_hash,
                        "preview_sha256": body.preview_sha256,
                        "expected_writer_revision": body.expected_writer_revision,
                        "request_fingerprint": request_fingerprint,
                        "response": proposal_response,
                    },
                )
            )
            return proposal_response

    @router.post("/repository-analyses/{analysis_id}/cancel")
    def cancel_repository_analysis(
        analysis_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_repository_analysis(session, analysis_id, ctx, lock=True)
            _cancel_repository_manuscript_turns(session, [row], purge_terminal=False)
            if row.status in {"queued", "fetching", "analyzing"}:
                row.cancel_requested = True
                row.status = "cancelled"
                row.error = ""
                row.error_code = ""
                row.finished_at = datetime.now(UTC)
                cancel_repository_analysis_jobs(session, [row.id])
                finish_ai_action(session, row.action_id, status="cancelled")
            return _repository_analysis_json(row)

    @router.delete("/repository-analyses/{analysis_id}")
    def delete_repository_analysis(
        analysis_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_repository_analysis(session, analysis_id, ctx, lock=True)
            _cancel_repository_manuscript_turns(session, [row], purge_terminal=True)
            pending_figure = session.scalar(
                select(FigureRow.id).where(
                    FigureRow.org_id == ctx.org_id,
                    FigureRow.repository_analysis_id == row.id,
                    FigureRow.status == "pending",
                )
            )
            if pending_figure is not None:
                raise HTTPException(
                    409,
                    "wait for linked figure rendering to finish before deleting the analysis",
                )
            cancel_repository_analysis_jobs(session, [row.id])
            finish_ai_action(session, row.action_id, status="cancelled")
            session.execute(
                update(FigureRow)
                .where(
                    FigureRow.org_id == ctx.org_id,
                    FigureRow.repository_analysis_id == row.id,
                )
                .values(repository_analysis_id=None)
            )
            session.delete(row)
            return {"ok": True}

    return router

"""Data Hub service: datasets routes (13 operations under /datasets)."""

import base64
import binascii
import hashlib
import shutil
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from sixsentences_server.agent.actions import bind_workspace_actions
from sixsentences_server.agent.events import emit_agent_event, safe_event_value
from sixsentences_server.agent.ledger import (
    agent_turn_action_id,
    current_agent_turn_row_id,
    fence_agent_turn,
)
from sixsentences_server.agent.runtime import review_execution_results
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.datahub.helpers import _owned_dataset
from sixsentences_server.api.shared.agent_turns import (
    SpecialistTurnRequest,
    _begin_specialist_chat_start,
    _ensure_specialist_user_message,
    _is_specialist_terminal_receipt,
    _lock_specialist_chat_resource,
    _normalize_specialist_artifacts,
    _persist_specialist_terminal_receipts_for_history,
    _reset_specialist_chat,
    _specialist_chat_sse,
    _specialist_chat_sync,
    _specialist_history_message_visible,
    _specialist_message_belongs_to_turn,
)
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.data import (
    _dataset_json,
    _dataset_path,
    _dataset_version_path,
    _figure_json,
    _figure_path,
)
from sixsentences_server.api.shared.entitlements import (
    _http_402,
    _require_capability,
    _require_storage,
)
from sixsentences_server.api.shared.http import _last_sse_event_id
from sixsentences_server.api.shared.models import _resolve_chat_model_for, _scoped_action_pool
from sixsentences_server.api.shared.projects import _owned_project, _project_event
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.context_history import load_context_rows
from sixsentences_server.core.db import (
    AnalysisRecipeRow,
    DatasetMessageRow,
    DatasetVersionRow,
    FigureRow,
    Org,
    ResearchDatasetRow,
    WriterDocumentRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    charge_credits,
    check_can_ask,
    check_dataset_import,
    question_cost,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.datasets.service import run_dataset_agent
from sixsentences_server.llm.base import LLMConfigError
from sixsentences_server.llm.models import ai_unavailable_message
from sixsentences_server.research_data import (
    DatasetImportError,
    dataset_failure_detail,
    parse_dataset,
    render_dataset_chart,
    render_forest_plot,
    render_funnel_plot,
    run_analysis,
)


def _specialist_result_artifacts(
    *, kind: str, resource_id: str, result: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Return links only for outputs a deterministic tool actually created."""
    if kind != "dataset":
        return []
    actions = result.get("actions")
    if not isinstance(actions, list):
        return []
    artifacts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for action in actions:
        if not isinstance(action, Mapping) or action.get("applied") is not True:
            continue
        title = str(action.get("label") or "Research output")[:500]
        figure_id = str(action.get("figure_id") or "").strip()
        analysis_id = str(action.get("analysis_id") or "").strip()
        artifact: dict[str, Any] | None = None
        if figure_id:
            artifact = {
                "id": figure_id,
                "title": title,
                "kind": "visual",
                "href": f"/figures?figure={figure_id}",
                "mime_type": "image/png",
            }
            byte_size = action.get("byte_size")
            if isinstance(byte_size, int) and byte_size >= 0:
                artifact["byte_size"] = byte_size
        elif analysis_id:
            artifact = {
                "id": analysis_id,
                "title": title,
                "kind": "table",
                "href": f"/data/{resource_id}?analysis={analysis_id}",
            }
        if artifact is None:
            continue
        identity = (str(artifact["kind"]), str(artifact["id"]))
        if identity not in seen:
            seen.add(identity)
            artifacts.append(artifact)
    return _normalize_specialist_artifacts(artifacts)


class DatasetCreate(BaseModel):
    filename: str = Field(default="", max_length=300)
    content_base64: str | None = Field(default=None, max_length=140000000)
    name: str = Field(default="", max_length=240)
    description: str = Field(default="", max_length=4000)
    provenance: str = Field(default="", max_length=4000)
    license: str = Field(default="Not specified", max_length=120)
    project_id: int | None = None


class DatasetPatch(BaseModel):
    name: str | None = Field(default=None, max_length=240)
    description: str | None = Field(default=None, max_length=4000)
    provenance: str | None = Field(default=None, max_length=4000)
    license: str | None = Field(default=None, max_length=120)
    project_id: int | None = None


class DatasetVersionCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=300)
    content_base64: str = Field(min_length=1, max_length=140000000)
    note: str = Field(default="", max_length=300)


class DatasetChartCreate(BaseModel):
    x_column: str = Field(min_length=1, max_length=200)
    y_column: str = Field(min_length=1, max_length=200)
    kind: str = Field(default="bar", pattern="^(bar|line|scatter)$")
    title: str = Field(default="Research result", max_length=200)


class DatasetChatCreate(SpecialistTurnRequest):
    question: str = Field(min_length=2, max_length=4000)
    model: str = Field(default="auto", max_length=60)


class DatasetMetaChartCreate(BaseModel):
    kind: str = Field(pattern="^(forest|funnel)$")
    label_column: str = Field(min_length=1, max_length=200)
    effect_column: str = Field(min_length=1, max_length=200)
    se_column: str = Field(min_length=1, max_length=200)
    title: str = Field(default="Meta-analysis", max_length=200)


def _meta_chart_figure(
    session: Session,
    ctx: AuthContext,
    dataset: ResearchDatasetRow,
    *,
    kind: str,
    label_column: str,
    effect_column: str,
    se_column: str,
    title: str,
) -> tuple[FigureRow, bytes]:
    """DerSimonian-Laird from the exact profile, drawn as forest or funnel."""
    _require_capability(session, ctx, Capability.STUDIO_BASIC)
    analysis = run_analysis(
        dict(dataset.profile or {}),
        kind="meta_analysis",
        definition={
            "label_column": label_column,
            "effect_column": effect_column,
            "se_column": se_column,
        },
    )
    image = (
        render_forest_plot(analysis, title)
        if kind == "forest"
        else render_funnel_plot(analysis, title)
    )
    _require_storage(session, ctx, len(image))
    fig = FigureRow(
        org_id=ctx.org_id,
        project_id=dataset.project_id,
        prompt=title,
        status="ok",
        model="Exact data renderer",
        config={
            "kind": "plot",
            "meta_chart": kind,
            "dataset_id": dataset.public_id,
            "dataset_name": dataset.name,
            "resolution": "2k",
            "aspect_ratio": "16:9",
            "review_passes": 0,
            "exact": True,
        },
        byte_size=len(image),
    )
    session.add(fig)
    session.flush()
    return (fig, image)


def dataset_chat(
    dataset_id: str,
    body: DatasetChatCreate,
    ctx: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """Grounded conversation about one dataset. The model answers from the
    exact profile and proposes operations; every number it returns was
    computed server-side by the deterministic recipes and renderer."""
    if current_agent_turn_row_id() is None:
        return _specialist_chat_sync(
            kind="dataset",
            resource_id=dataset_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            worker=lambda: dataset_chat(dataset_id, body, ctx),
            authorize=lambda session: _owned_dataset(session, dataset_id, ctx),
        )
    chart_files: list[tuple[int, bytes]] = []
    with db_session() as session:
        _begin_specialist_chat_start(session)
        chat_model = _resolve_chat_model_for(session, ctx, body.model)
        row = _owned_dataset(session, dataset_id, ctx)
        _lock_specialist_chat_resource(session, row)
        org = session.get(Org, ctx.org_id)
        assert org is not None
        try:
            plan = check_can_ask(
                session,
                org,
                multiplier=chat_model.multiplier,
                input_chars=len(body.question),
                context_size=None,
            )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        dataset_base_credits = question_cost(
            chat_model.multiplier,
            plan=plan,
            input_chars=len(body.question),
            context_size=None,
        )
        versions = session.scalars(
            select(DatasetVersionRow)
            .where(DatasetVersionRow.dataset_id == row.id)
            .order_by(DatasetVersionRow.version.desc())
            .limit(10)
        ).all()
        history = load_context_rows(
            session,
            DatasetMessageRow,
            resource_column=DatasetMessageRow.dataset_id,
            resource_id=row.id,
            org_id=row.org_id,
            current_request=body.question,
        )
        try:
            with _scoped_action_pool(
                session,
                org,
                action="dataset_chat",
                resource_type="dataset",
                resource_id=row.id,
                model_id=chat_model.id,
                action_id=agent_turn_action_id(ctx.org_id, body.turn_id),
                reserve_credits=dataset_base_credits,
                settle_reserved_credits=False,
            ) as pool:
                turn = run_dataset_agent(
                    pool,
                    request=body.question,
                    name=row.name,
                    description=row.description,
                    provenance=row.provenance,
                    license=row.license,
                    format=row.format,
                    row_count=row.row_count,
                    profile=dict(row.profile or {}),
                    versions=[
                        {
                            "version": version.version,
                            "filename": version.filename,
                            "rows": version.row_count,
                            "note": version.note,
                        }
                        for version in versions
                    ],
                    history=[
                        {"role": message.role, "content": message.content}
                        for message in reversed(history)
                        if not _is_specialist_terminal_receipt(message)
                        and (not _specialist_message_belongs_to_turn(message, body.turn_id))
                    ],
                    language=ctx.language,
                    assistant_preferences=ctx.assistant_preferences,
                )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        except LLMConfigError as exc:
            raise HTTPException(503, ai_unavailable_message()) from exc
        results: list[dict[str, Any]] = []
        profile_changed = False

        def record_failure(operation: str, label: str, detail: str) -> None:
            failure = {
                "operation": operation,
                "applied": False,
                "label": label,
                "detail": detail,
            }
            results.append(failure)
            emit_agent_event(
                "tool.failed",
                tool=f"dataset.{operation or 'run_action'}",
                label=label,
                detail=detail,
                output=safe_event_value(failure),
            )

        for action in turn.actions:
            operation = str(action.get("operation") or "")
            action_label = str(
                action.get("name") or action.get("title") or operation.replace("_", " ")
            )[:240]
            emit_agent_event(
                "tool.started",
                tool=f"dataset.{operation or 'run_action'}",
                label=action_label or "Run the data operation",
                detail="Running this validated step against the complete stored dataset.",
                input=safe_event_value(action),
            )
            if operation == "run_analysis":
                label = str(action.get("name") or "Dataset analysis").strip()[:240]
                label = label or "Dataset analysis"
                analysis_definition = dict(action.get("definition") or {})
                try:
                    analysis = run_analysis(
                        dict(row.profile or {}),
                        kind=str(action.get("kind") or ""),
                        definition=analysis_definition,
                    )
                except DatasetImportError as exc:
                    record_failure(
                        operation,
                        label,
                        dataset_failure_detail(
                            exc, column=str(analysis_definition.get("column") or "")
                        ),
                    )
                    continue
                version = (
                    session.scalar(
                        select(func.max(DatasetVersionRow.version)).where(
                            DatasetVersionRow.dataset_id == row.id
                        )
                    )
                    or 1
                )
                recipe = AnalysisRecipeRow(
                    org_id=ctx.org_id,
                    project_id=row.project_id,
                    dataset_id=row.id,
                    dataset_version=version,
                    name=label,
                    kind=str(action.get("kind") or ""),
                    definition=dict(action.get("definition") or {}),
                    result=analysis,
                    status="ready",
                    created_by=ctx.user_id,
                )
                session.add(recipe)
                session.flush()
                results.append(
                    {
                        "operation": operation,
                        "applied": True,
                        "label": label,
                        "kind": str(action.get("kind") or ""),
                        "definition": dict(action.get("definition") or {}),
                        "result": analysis,
                        "analysis_id": recipe.public_id,
                    }
                )
                emit_agent_event(
                    "tool.completed",
                    tool="dataset.run_analysis",
                    label=label,
                    detail="The deterministic analysis completed on the stored dataset.",
                    output=safe_event_value(analysis),
                    result_count=1,
                )
                continue
            if operation == "create_chart":
                x_col = str(action.get("x_column") or "")
                y_col = str(action.get("y_column") or "")
                chart_kind = str(action.get("kind") or "bar")
                title = str(action.get("title") or "").strip() or f"{y_col} by {x_col}"
                try:
                    _require_capability(session, ctx, Capability.STUDIO_BASIC)
                    image = render_dataset_chart(
                        dict(row.profile or {}),
                        x_column=x_col,
                        y_column=y_col,
                        kind=chart_kind,
                        title=title,
                    )
                except EntitlementError:
                    record_failure(
                        operation,
                        title,
                        "Exact charts need a plan with the Visual Lab.",
                    )
                    continue
                except DatasetImportError as exc:
                    record_failure(operation, title, dataset_failure_detail(exc))
                    continue
                _require_storage(session, ctx, len(image))
                fig = FigureRow(
                    org_id=ctx.org_id,
                    project_id=row.project_id,
                    prompt=title,
                    status="ok",
                    model="Exact data renderer",
                    config={
                        "kind": "plot",
                        "chart_kind": chart_kind,
                        "dataset_id": row.public_id,
                        "dataset_name": row.name,
                        "x_column": x_col,
                        "y_column": y_col,
                        "resolution": "2k",
                        "aspect_ratio": "16:9",
                        "review_passes": 0,
                        "exact": True,
                    },
                    byte_size=len(image),
                )
                session.add(fig)
                session.flush()
                chart_files.append((fig.id, image))
                results.append(
                    {
                        "operation": operation,
                        "applied": True,
                        "label": title,
                        "figure_id": fig.public_id,
                        "byte_size": len(image),
                        "kind": chart_kind,
                        "x_column": x_col,
                        "y_column": y_col,
                    }
                )
                emit_agent_event(
                    "tool.completed",
                    tool="dataset.create_chart",
                    label=title,
                    detail="The chart was rendered from exact stored values.",
                    output=safe_event_value(results[-1]),
                    result_count=1,
                )
                continue
            if operation == "create_meta_chart":
                meta_kind = str(action.get("kind") or "forest")
                title = str(action.get("title") or "").strip() or "Meta-analysis"
                try:
                    fig, image = _meta_chart_figure(
                        session,
                        ctx,
                        row,
                        kind=meta_kind,
                        label_column=str(action.get("label_column") or ""),
                        effect_column=str(action.get("effect_column") or ""),
                        se_column=str(action.get("se_column") or ""),
                        title=title,
                    )
                except EntitlementError:
                    record_failure(
                        operation,
                        title,
                        "Exact charts need a plan with the Visual Lab.",
                    )
                    continue
                except DatasetImportError as exc:
                    record_failure(operation, title, dataset_failure_detail(exc))
                    continue
                chart_files.append((fig.id, image))
                results.append(
                    {
                        "operation": operation,
                        "applied": True,
                        "label": title,
                        "figure_id": fig.public_id,
                        "byte_size": len(image),
                        "kind": meta_kind,
                    }
                )
                emit_agent_event(
                    "tool.completed",
                    tool="dataset.create_meta_chart",
                    label=title,
                    detail="The meta-analysis visual was rendered from validated columns.",
                    output=safe_event_value(results[-1]),
                    result_count=1,
                )
                continue
            if operation == "set_profile":
                changes = dict(action.get("changes") or {})
                limits = {
                    "name": 240,
                    "description": 4000,
                    "provenance": 4000,
                    "license": 120,
                }
                before_profile = {
                    field: getattr(row, field) for field in limits if field in changes
                }
                for field, limit in limits.items():
                    if field not in changes:
                        continue
                    value = str(changes[field] or "").strip()[:limit]
                    if field == "name" and (not value):
                        continue
                    if field == "license" and (not value):
                        value = "Not specified"
                    setattr(row, field, value)
                    profile_changed = True
                if profile_changed:
                    row.updated_at = datetime.now(UTC)
                after_profile = {field: getattr(row, field) for field in limits if field in changes}
                results.append(
                    {
                        "operation": operation,
                        "applied": profile_changed,
                        "label": "Updated the dataset profile",
                    }
                )
                emit_agent_event(
                    "change.completed" if profile_changed else "tool.failed",
                    tool="dataset.set_profile",
                    label="Updated the dataset profile",
                    input=safe_event_value(action),
                    output=safe_event_value(results[-1]),
                    before=safe_event_value(before_profile),
                    after=safe_event_value(after_profile),
                    applied=profile_changed,
                )
                continue
            if operation == "render_visual":
                results.append(
                    {
                        "operation": operation,
                        "applied": True,
                        "label": "Visual brief prepared",
                        "prompt": str(action.get("prompt") or "")[:1000],
                    }
                )
                emit_agent_event(
                    "tool.completed",
                    tool="dataset.prepare_visual",
                    label="Scientific visual brief prepared",
                    detail="The brief is ready for explicit confirmation in Visual Lab.",
                    output=safe_event_value(results[-1]),
                    result_count=1,
                )
                continue
        answer = turn.answer
        if results:
            try:
                with _scoped_action_pool(
                    session,
                    org,
                    action="dataset_chat_result_review",
                    resource_type="dataset",
                    resource_id=row.id,
                    model_id=chat_model.id,
                    action_id=agent_turn_action_id(ctx.org_id, body.turn_id, "result_review"),
                ) as result_pool:
                    reviewed = review_execution_results(
                        result_pool,
                        workspace="dataset",
                        request=body.question,
                        initial_answer=turn.answer,
                        executed_results=results,
                        language=ctx.language,
                    )
                answer = reviewed.answer
            except (EntitlementError, LLMConfigError):
                emit_agent_event(
                    "checkpoint.completed",
                    tool="dataset.inspect_results",
                    label="Dataset results ready",
                    detail="The completed dataset work is ready to review in the Data Hub.",
                    output=safe_event_value(results),
                    result_count=len(results),
                )
        artifacts = _specialist_result_artifacts(
            kind="dataset", resource_id=row.public_id, result={"actions": results}
        )
        fence_agent_turn(session)
        assistant_message = DatasetMessageRow(
            org_id=ctx.org_id,
            dataset_id=row.id,
            role="assistant",
            content=answer,
            payload={
                "actions": results,
                "artifacts": artifacts,
                "dataset_updated": profile_changed,
                "workspace_actions": bind_workspace_actions(
                    turn.workspace_actions,
                    project_id=row.project_id,
                    source_type="dataset",
                    source_id=row.public_id,
                    source_title=row.name,
                    source_numeric_id=row.id,
                ),
            },
        )
        _ensure_specialist_user_message(
            session,
            kind="dataset",
            resource_id=row.public_id,
            org_id=ctx.org_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
        )
        session.add(assistant_message)
        charge_credits(
            session,
            org,
            action="question",
            credits=dataset_base_credits,
            model=chat_model.id,
        )
        session.flush()
        response_payload = {
            "message_id": assistant_message.id,
            "answer": answer,
            "actions": results,
            "artifacts": artifacts,
            "workspace_actions": bind_workspace_actions(
                turn.workspace_actions,
                project_id=row.project_id,
                source_type="dataset",
                source_id=row.public_id,
                source_title=row.name,
                source_numeric_id=row.id,
            ),
            "dataset": _dataset_json(row, full=True),
        }
    for fig_id, image in chart_files:
        _figure_path(fig_id).write_bytes(image)
    return response_payload


def build_router(ctx: AppContext) -> APIRouter:
    """Register the datasets routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/datasets", status_code=201)
    def create_dataset(
        body: DatasetCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        safe = Path(body.filename).name if body.filename else ""
        blob = b""
        parsed = None
        if body.content_base64:
            try:
                blob = base64.b64decode(body.content_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(422, "invalid base64 payload") from exc
            if len(blob) > 100000000:
                raise HTTPException(422, "datasets are limited to 100 MB")
            with db_session() as entitlement_session:
                org = entitlement_session.get(Org, ctx.org_id)
                assert org is not None
                try:
                    check_dataset_import(org, byte_size=len(blob), row_count=0)
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
            try:
                parsed = parse_dataset(blob, safe)
            except DatasetImportError as exc:
                raise HTTPException(422, str(exc)) from exc
        fallback = Path(safe).stem.replace("-", " ").replace("_", " ")
        with db_session() as session:
            org = session.get(Org, ctx.org_id)
            assert org is not None
            if parsed is not None:
                try:
                    check_dataset_import(org, byte_size=len(blob), row_count=len(parsed.rows))
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
            _require_storage(session, ctx, len(blob) * 2)
            if body.project_id is not None:
                _owned_project(session, body.project_id, ctx)
            row = ResearchDatasetRow(
                org_id=ctx.org_id,
                project_id=body.project_id,
                name=body.name.strip() or fallback or "Untitled dataset",
                filename=safe,
                description=body.description.strip(),
                provenance=body.provenance.strip(),
                license=body.license.strip() or "Not specified",
                format=parsed.format if parsed else "",
                row_count=len(parsed.rows) if parsed else 0,
                byte_size=len(blob),
                profile=parsed.profile if parsed else {"columns": [], "preview": []},
            )
            session.add(row)
            session.flush()
            if parsed is not None:
                session.add(
                    DatasetVersionRow(
                        org_id=ctx.org_id,
                        dataset_id=row.id,
                        version=1,
                        filename=safe,
                        checksum=hashlib.sha256(blob).hexdigest(),
                        byte_size=len(blob),
                        row_count=len(parsed.rows),
                        profile=parsed.profile,
                        note="Initial import",
                        created_by=ctx.user_id,
                    )
                )
            if body.project_id is not None:
                project = _owned_project(session, body.project_id, ctx)
                _project_event(session, project, ctx, "dataset_added", {"dataset_id": row.id})
            resolved_id = row.id
            payload = _dataset_json(row, full=True)
        if parsed is not None:
            _dataset_path(resolved_id, safe).write_bytes(blob)
            _dataset_version_path(resolved_id, 1, safe).write_bytes(blob)
        return payload

    @router.get("/datasets")
    def list_datasets(ctx: AuthContext = Depends(require_auth)) -> list[dict[str, Any]]:
        with db_session() as session:
            rows = session.scalars(
                select(ResearchDatasetRow)
                .where(ResearchDatasetRow.org_id == ctx.org_id)
                .order_by(ResearchDatasetRow.updated_at.desc())
            ).all()
            return [_dataset_json(row, full=False) for row in rows]

    @router.get("/datasets/{dataset_id}")
    def get_dataset(dataset_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            return _dataset_json(_owned_dataset(session, dataset_id, ctx), full=True)

    @router.patch("/datasets/{dataset_id}")
    def patch_dataset(
        dataset_id: str, body: DatasetPatch, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_dataset(session, dataset_id, ctx)
            for field in ("name", "description", "provenance", "license"):
                value = getattr(body, field)
                if value is not None:
                    setattr(row, field, value.strip() or getattr(row, field))
            if "project_id" in body.model_fields_set:
                if body.project_id is not None:
                    project = _owned_project(session, body.project_id, ctx)
                    _project_event(session, project, ctx, "dataset_added", {"dataset_id": row.id})
                row.project_id = body.project_id
            session.flush()
            return _dataset_json(row, full=True)

    @router.get("/datasets/{dataset_id}/versions")
    def list_dataset_versions(
        dataset_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            dataset = _owned_dataset(session, dataset_id, ctx)
            rows = session.scalars(
                select(DatasetVersionRow)
                .where(DatasetVersionRow.dataset_id == dataset.id)
                .order_by(DatasetVersionRow.version.desc())
            ).all()
            return [
                {
                    "id": row.id,
                    "version": row.version,
                    "filename": row.filename,
                    "checksum": row.checksum,
                    "byte_size": row.byte_size,
                    "row_count": row.row_count,
                    "note": row.note,
                    "created_by": row.created_by,
                    "created_at": row.created_at.isoformat(),
                }
                for row in rows
            ]

    @router.post("/datasets/{dataset_id}/versions", status_code=201)
    def create_dataset_version(
        dataset_id: str,
        body: DatasetVersionCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        safe = Path(body.filename).name
        try:
            blob = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "invalid base64 payload") from exc
        if len(blob) > 100000000:
            raise HTTPException(422, "datasets are limited to 100 MB")
        with db_session() as entitlement_session:
            org = entitlement_session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_dataset_import(org, byte_size=len(blob), row_count=0)
            except EntitlementError as exc:
                raise _http_402(exc) from exc
        try:
            parsed = parse_dataset(blob, safe)
        except DatasetImportError as exc:
            raise HTTPException(422, str(exc)) from exc
        with db_session() as session:
            dataset = _owned_dataset(session, dataset_id, ctx)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_dataset_import(org, byte_size=len(blob), row_count=len(parsed.rows))
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            _require_storage(session, ctx, len(blob) + (len(blob) - dataset.byte_size))
            latest = (
                session.scalar(
                    select(func.max(DatasetVersionRow.version)).where(
                        DatasetVersionRow.dataset_id == dataset.id
                    )
                )
                or 0
            )
            version = latest + 1
            row = DatasetVersionRow(
                org_id=ctx.org_id,
                dataset_id=dataset.id,
                version=version,
                filename=safe,
                checksum=hashlib.sha256(blob).hexdigest(),
                byte_size=len(blob),
                row_count=len(parsed.rows),
                profile=parsed.profile,
                note=body.note.strip(),
                created_by=ctx.user_id,
            )
            session.add(row)
            old_filename = dataset.filename
            dataset.filename = safe
            dataset.format = parsed.format
            dataset.row_count = len(parsed.rows)
            dataset.byte_size = len(blob)
            dataset.profile = parsed.profile
            if dataset.project_id is not None:
                project = _owned_project(session, dataset.project_id, ctx)
                _project_event(
                    session,
                    project,
                    ctx,
                    "dataset_version_created",
                    {"dataset_id": dataset.id, "version": version},
                )
            session.flush()
            payload = {
                "id": row.id,
                "version": row.version,
                "checksum": row.checksum,
                "row_count": row.row_count,
                "note": row.note,
            }
            resolved_id = dataset.id
        old_path = _dataset_path(resolved_id, old_filename)
        if old_path != _dataset_path(resolved_id, safe):
            old_path.unlink(missing_ok=True)
        _dataset_path(resolved_id, safe).write_bytes(blob)
        _dataset_version_path(resolved_id, version, safe).write_bytes(blob)
        return payload

    @router.delete("/datasets/{dataset_id}")
    def delete_dataset(
        dataset_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_dataset(session, dataset_id, ctx)
            resolved_id, filename, public_id = (row.id, row.filename, row.public_id)
            docs = session.scalars(
                select(WriterDocumentRow).where(WriterDocumentRow.org_id == ctx.org_id)
            ).all()
            for doc in docs:
                if public_id in list(doc.dataset_ids or []):
                    doc.dataset_ids = [
                        value for value in list(doc.dataset_ids or []) if value != public_id
                    ]
            session.execute(delete(AnalysisRecipeRow).where(AnalysisRecipeRow.dataset_id == row.id))
            session.execute(delete(DatasetVersionRow).where(DatasetVersionRow.dataset_id == row.id))
            session.delete(row)
        _dataset_path(resolved_id, filename).unlink(missing_ok=True)
        shutil.rmtree(
            get_settings().data_dir / "datasets" / "versions" / str(resolved_id),
            ignore_errors=True,
        )
        return {"ok": True}

    @router.post("/datasets/{dataset_id}/chart", status_code=201)
    def create_dataset_chart(
        dataset_id: str,
        body: DatasetChartCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            dataset = _owned_dataset(session, dataset_id, ctx)
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
            try:
                image = render_dataset_chart(
                    dict(dataset.profile or {}),
                    x_column=body.x_column,
                    y_column=body.y_column,
                    kind=body.kind,
                    title=body.title.strip() or dataset.name,
                )
            except DatasetImportError as exc:
                raise HTTPException(422, str(exc)) from exc
            _require_storage(session, ctx, len(image))
            fig = FigureRow(
                org_id=ctx.org_id,
                project_id=dataset.project_id,
                prompt=body.title.strip() or f"{body.y_column} by {body.x_column}",
                status="ok",
                model="Exact data renderer",
                config={
                    "kind": "plot",
                    "chart_kind": body.kind,
                    "dataset_id": dataset.public_id,
                    "dataset_name": dataset.name,
                    "x_column": body.x_column,
                    "y_column": body.y_column,
                    "resolution": "2k",
                    "aspect_ratio": "16:9",
                    "review_passes": 0,
                    "exact": True,
                },
                byte_size=len(image),
            )
            session.add(fig)
            session.flush()
            payload = _figure_json(fig, None)
            resolved_id = fig.id
        _figure_path(resolved_id).write_bytes(image)
        return payload

    @router.post("/datasets/{dataset_id}/meta-chart", status_code=201)
    def create_dataset_meta_chart(
        dataset_id: str,
        body: DatasetMetaChartCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            dataset = _owned_dataset(session, dataset_id, ctx)
            try:
                fig, image = _meta_chart_figure(
                    session,
                    ctx,
                    dataset,
                    kind=body.kind,
                    label_column=body.label_column,
                    effect_column=body.effect_column,
                    se_column=body.se_column,
                    title=body.title.strip() or "Meta-analysis",
                )
            except DatasetImportError as exc:
                raise HTTPException(422, str(exc)) from exc
            payload = _figure_json(fig, None)
            resolved_id = fig.id
        _figure_path(resolved_id).write_bytes(image)
        return payload

    @router.get("/datasets/{dataset_id}/chat")
    def dataset_chat_history(
        dataset_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            row = _owned_dataset(session, dataset_id, ctx)
            _persist_specialist_terminal_receipts_for_history(
                session,
                kind="dataset",
                resource_id=dataset_id,
                org_id=ctx.org_id,
                user_id=ctx.user_id,
            )
            messages = session.scalars(
                select(DatasetMessageRow)
                .where(DatasetMessageRow.dataset_id == row.id)
                .order_by(DatasetMessageRow.created_at, DatasetMessageRow.id)
            ).all()
            return [
                {
                    "id": message.id,
                    "role": message.role,
                    "content": message.content,
                    "payload": message.payload,
                    "created_at": message.created_at.isoformat(),
                }
                for message in messages
                if _specialist_history_message_visible(message, user_id=ctx.user_id)
            ]

    @router.delete("/datasets/{dataset_id}/chat")
    def clear_dataset_chat(
        dataset_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            dataset = _owned_dataset(session, dataset_id, ctx)
            return _reset_specialist_chat(
                session,
                kind="dataset",
                resource_id=dataset.public_id,
                resource=dataset,
                org_id=ctx.org_id,
            )

    router.post("/datasets/{dataset_id}/chat")(dataset_chat)

    @router.post("/datasets/{dataset_id}/chat/stream")
    def dataset_chat_stream(
        dataset_id: str,
        body: DatasetChatCreate,
        request: Request,
        ctx: AuthContext = Depends(require_auth),
    ) -> StreamingResponse:
        return _specialist_chat_sse(
            kind="dataset",
            resource_id=dataset_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            last_event_id=_last_sse_event_id(request),
            worker=lambda: dataset_chat(dataset_id, body, ctx),
            authorize=lambda session: _owned_dataset(session, dataset_id, ctx),
        )

    return router

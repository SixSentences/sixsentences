"""Data Hub service: figures routes (8 operations under /figures)."""

import base64
import binascii
import json
import re
import secrets
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.datahub.helpers import (
    _REPOSITORY_FIGURE_STYLE_BRIEF,
    _figure_input_file,
    _owned_dataset,
    _owned_repository_analysis,
    _private_downstream_repository_values,
    _repository_figure_config,
    _repository_provenance_envelope,
)
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.data import _figure_json, _figure_path
from sixsentences_server.api.shared.entitlements import (
    _finish_resource_actions,
    _http_402,
    _require_storage,
)
from sixsentences_server.api.shared.projects import _owned_project, _project_event
from sixsentences_server.api.shared.runs import _owned_run
from sixsentences_server.api.shared.writer import _owned_writer_doc, _writer_assets_dir
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    FigureRow,
    Org,
    Project,
    RepositoryAnalysisRow,
    ResearchDatasetRow,
    Run,
    WriterAssetRow,
    WriterDocumentRow,
    WriterMessageRow,
    db_session,
)
from sixsentences_server.core.db import companion_paper_run_owner as _companion_paper_run_owner
from sixsentences_server.core.entitlements import (
    EntitlementError,
    begin_ai_action,
    charge_credits,
    check_capability,
    check_credits,
    check_figure_slot,
    figure_cost,
    plan_for_org,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.figures.limits import FIGURE_PROMPT_MAX_CHARACTERS
from sixsentences_server.figures.service import (
    FigureInputError,
    figure_model_ids,
    figure_pipeline,
    normalize_input_image,
    repair_legacy_output,
    resolve_figure_model,
)
from sixsentences_server.jobs import enqueue_job
from sixsentences_server.repositories.schemas import (
    grounding_sha256,
    validated_provenance_snapshot,
    validated_renderer_context,
)


class FigureCreate(BaseModel):
    prompt: str = Field(min_length=3, max_length=FIGURE_PROMPT_MAX_CHARACTERS)
    title: str = Field(default="", max_length=240)
    run_id: int | None = None
    dataset_id: str | None = Field(default=None, max_length=40)
    repository_analysis_id: str | None = Field(default=None, max_length=40)
    project_id: int | None = None
    model: str = Field(default="auto", max_length=40)
    kind: str = Field(default="method", pattern="^(method|architecture|flow|concept|plot|refine)$")
    resolution: str = Field(default="2k", pattern="^(1k|2k|4k)$")
    aspect_ratio: str = Field(default="4:3", pattern="^(1:1|4:3|3:2|16:9|2:3)$")
    review_passes: int = Field(default=1, ge=0, le=2)
    source_image_base64: str | None = Field(default=None, max_length=16000000)
    source_figure_id: str | None = Field(default=None, max_length=40)
    writer_document_id: str | None = Field(default=None, max_length=40)
    writer_message_id: int | None = Field(default=None, ge=1)


class FigureAttach(BaseModel):
    document_id: str = Field(min_length=1, max_length=40)


class FigureUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=240)
    project_id: int | None = None


def _figure_bytes(fig: FigureRow) -> bytes:
    """Return a full-frame figure without rewriting its stored original."""
    blob = _figure_path(fig.id).read_bytes()
    config = dict(fig.config or {})
    if config.get("resolution") and int(config.get("format_version", 1)) < 2:
        return repair_legacy_output(blob)
    return blob


def _expire_stalled_figure(fig: FigureRow) -> None:
    """Turn an orphaned in-process render into an actionable retry state."""
    if fig.status != "pending":
        return
    created_at = fig.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    review_passes = int((fig.config or {}).get("review_passes", 0))
    grace_minutes = 5 + review_passes * 4
    if datetime.now(UTC) - created_at < timedelta(minutes=grace_minutes):
        return
    fig.status = "error"
    fig.error = "Rendering was interrupted or timed out. Edit the brief and retry."
    stalled_config = dict(fig.config or {})
    active = str(stalled_config.get("active_stage") or "")
    stages = [dict(stage) for stage in stalled_config.get("pipeline", [])]
    for stage in stages:
        if stage.get("id") == active:
            stage["status"] = "failed"
            stage["detail"] = "The render was interrupted"
    stalled_config["pipeline"] = stages
    stalled_config["active_stage"] = ""
    fig.config = stalled_config


def _owned_figure(session: Session, figure_id: str, ctx: AuthContext) -> FigureRow:
    fig = session.scalar(select(FigureRow).where(FigureRow.public_id == figure_id))
    if fig is None and figure_id.isdigit():
        fig = session.get(FigureRow, int(figure_id))
    if fig is None or fig.org_id != ctx.org_id:
        raise HTTPException(404, "figure not found")
    return fig


def _asset_slug(text: str) -> str:
    """A LaTeX-safe, human-readable basename: ascii, lowercase, hyphens."""
    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub("[^a-z0-9]+", "-", normalized.lower()).strip("-")
    return slug[:48].rstrip("-")


def build_router(ctx: AppContext) -> APIRouter:
    """Register the figures routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/figures", status_code=202)
    def create_figure(
        body: FigureCreate,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Generate a publication-ready scientific figure from a prompt,
        optionally grounded in a finished search's audited record. Renders
        in the background; poll the figure for ok/error."""
        from sixsentences_server.api.datahub.jobs import _execute_figure

        if body.repository_analysis_id is not None and any(
            value is not None
            for value in (
                body.run_id,
                body.dataset_id,
                body.source_image_base64,
                body.source_figure_id,
                body.writer_document_id,
                body.writer_message_id,
            )
        ):
            raise HTTPException(
                422,
                "repository_analysis_id cannot be combined with another grounding source",
            )
        if body.writer_message_id is not None and body.writer_document_id is None:
            raise HTTPException(422, "writer_message_id requires writer_document_id")
        if body.run_id is not None:
            with db_session() as session:
                candidate_run = _owned_run(session, body.run_id, ctx)
                if _companion_paper_run_owner(candidate_run) is not None:
                    raise HTTPException(
                        409,
                        "Private Companion paper chats cannot be linked to shared figures",
                    )
        settings = get_settings()
        provider = "google" if settings.gemini_enabled else ""
        if not provider:
            raise HTTPException(
                409,
                "Figure generation is temporarily unavailable in this workspace. Please contact support.",
            )
        if body.model not in figure_model_ids():
            raise HTTPException(422, "unknown figure model")
        resolved_model = resolve_figure_model(body.model, provider, settings.figure_model)
        with db_session() as session:
            if (
                body.repository_analysis_id is not None
                and session.get_bind().dialect.name == "sqlite"
            ):
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_capability(org, Capability.STUDIO_BASIC)
                if body.resolution == "4k" or body.review_passes > 1:
                    check_capability(org, Capability.RESEARCH_STUDIO)
                plan = plan_for_org(org)
                check_figure_slot(session, org)
                scale = {"1k": 0.7, "2k": 1.0, "4k": 1.8}[body.resolution]
                scale += body.review_passes * 0.75
                cost = max(1, round(figure_cost(plan) * scale))
                check_credits(session, org, cost)
                _require_storage(
                    session,
                    ctx,
                    {"1k": 5000000, "2k": 10000000, "4k": 20000000}[body.resolution],
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            run: Run | None = None
            if body.run_id is not None:
                run = _owned_run(session, body.run_id, ctx)
            dataset: ResearchDatasetRow | None = None
            if body.dataset_id:
                dataset = _owned_dataset(session, body.dataset_id, ctx)
            repository_analysis: RepositoryAnalysisRow | None = None
            repository_renderer_context: str | None = None
            repository_grounding: dict[str, object] | None = None
            repository_config: dict[str, Any] | None = None
            repository_project: Project | None = None
            repository_project_id: int | None = None
            if body.repository_analysis_id:
                repository_preview = _owned_repository_analysis(
                    session, body.repository_analysis_id, ctx
                )
                repository_project_id = (
                    body.project_id
                    if body.project_id is not None
                    else repository_preview.project_id
                )
                if repository_project_id is not None:
                    repository_project = _owned_project(
                        session, repository_project_id, ctx, lock=True
                    )
                repository_analysis = _owned_repository_analysis(
                    session, body.repository_analysis_id, ctx, lock=True
                )
                if repository_analysis.project_id != repository_project_id:
                    raise HTTPException(
                        409,
                        "repository project changed while the figure was being created; retry",
                    )
                if repository_analysis.status != "ready":
                    raise HTTPException(
                        409,
                        "repository analysis must be ready before creating a figure",
                    )
                if body.prompt.strip() != repository_analysis.goal.strip():
                    raise HTTPException(
                        409,
                        {
                            "code": "repository_goal_mismatch",
                            "message": "The visual explanation changed after repository analysis. Analyze it again.",
                        },
                    )
                try:
                    downstream_spec, downstream_evidence = _private_downstream_repository_values(
                        repository_analysis
                    )
                    repository_renderer_context = validated_renderer_context(
                        downstream_spec,
                        downstream_evidence,
                        opaque_ids=repository_analysis.repository_access == "private",
                    )
                    repository_grounding = validated_provenance_snapshot(
                        dict(repository_analysis.diagram_spec or {}),
                        list(repository_analysis.evidence or []),
                    )
                except (TypeError, ValueError) as exc:
                    raise HTTPException(
                        409,
                        "repository analysis no longer has a valid evidence-backed diagram spec",
                    ) from exc
                repository_config = _repository_figure_config(repository_analysis)
                assert repository_renderer_context
            writer_doc: WriterDocumentRow | None = None
            if body.writer_document_id:
                writer_doc = _owned_writer_doc(session, body.writer_document_id, ctx)
                if body.writer_message_id is None:
                    raise HTTPException(422, "Writer visual requests need an assistant message")
                writer_message = session.get(WriterMessageRow, body.writer_message_id)
                if (
                    writer_message is None
                    or writer_message.document_id != writer_doc.id
                    or writer_message.role != "assistant"
                ):
                    raise HTTPException(404, "Writer visual request not found")
                proposal = dict(writer_message.payload or {}).get("visual_request")
                requested = {
                    "prompt": body.prompt.strip(),
                    "kind": body.kind,
                    "aspect_ratio": body.aspect_ratio,
                    "resolution": body.resolution,
                    "review_passes": body.review_passes,
                }
                if not isinstance(proposal, dict) or any(
                    (proposal.get(key) != value for key, value in requested.items())
                ):
                    raise HTTPException(
                        409,
                        "The confirmed render no longer matches the Writer proposal",
                    )
                prior_writer_figures = session.scalars(
                    select(FigureRow)
                    .where(FigureRow.org_id == ctx.org_id)
                    .order_by(FigureRow.id.desc())
                ).all()
                for prior in prior_writer_figures:
                    config = dict(prior.config or {})
                    if (
                        config.get("writer_document_id") == writer_doc.public_id
                        and config.get("writer_message_id") == writer_message.id
                    ):
                        _expire_stalled_figure(prior)
                        if prior.status != "error":
                            return _figure_json(prior, None)
                        break
            source_image: bytes | None = None
            source_meta: dict[str, Any] | None = None
            if body.source_image_base64 and body.source_figure_id:
                raise HTTPException(
                    422, "send either an uploaded image or a source figure, not both"
                )
            if body.source_image_base64:
                try:
                    raw_input = base64.b64decode(body.source_image_base64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise HTTPException(422, "source_image_base64 is not valid base64") from exc
                if len(raw_input) > 12000000:
                    raise HTTPException(422, "source images are limited to 12 MB")
                try:
                    source_image = normalize_input_image(raw_input)
                except FigureInputError as exc:
                    raise HTTPException(422, str(exc)) from exc
                source_meta = {"type": "redraw_upload"}
            elif body.source_figure_id:
                origin = session.scalar(
                    select(FigureRow).where(
                        FigureRow.public_id == body.source_figure_id,
                        FigureRow.org_id == ctx.org_id,
                    )
                )
                if origin is None or origin.status != "ok":
                    raise HTTPException(404, "source figure not found")
                origin_path = _figure_path(origin.id)
                if not origin_path.exists():
                    raise HTTPException(404, "the source figure image is gone")
                try:
                    source_image = normalize_input_image(origin_path.read_bytes())
                except FigureInputError as exc:
                    raise HTTPException(422, str(exc)) from exc
                origin_source = dict(origin.config or {}).get("source")
                source_meta = {
                    "type": "redraw_figure",
                    "figure_id": origin.public_id,
                    **({"source": origin_source} if origin_source else {}),
                }
            project_id = body.project_id
            if project_id is None and run is not None:
                project_id = run.project_id
            if project_id is None and dataset is not None:
                project_id = dataset.project_id
            if project_id is None and repository_analysis is not None:
                project_id = repository_analysis.project_id
            if project_id is None and writer_doc is not None:
                project_id = writer_doc.project_id
            project = (
                repository_project
                if repository_project is not None and project_id == repository_project.id
                else _owned_project(session, project_id, ctx, lock=True)
                if project_id is not None
                else None
            )
            repository_provenance = (
                _repository_provenance_envelope(repository_analysis, repository_grounding)
                if repository_analysis is not None and repository_grounding is not None
                else None
            )
            repository_grounding_sha256 = (
                grounding_sha256(repository_provenance) if repository_provenance is not None else ""
            )
            private_grounding = (
                repository_provenance.get("grounding")
                if repository_provenance is not None
                else None
            )
            persisted_repository_grounding = (
                dict(private_grounding)
                if repository_analysis is not None
                and repository_analysis.repository_access == "private"
                and isinstance(private_grounding, dict)
                else repository_grounding
            )
            charge_credits(
                session,
                org,
                action="figure",
                credits=cost,
                run_id=run.id if run else None,
                model=resolved_model,
            )
            figure_prompt = (
                _REPOSITORY_FIGURE_STYLE_BRIEF
                if repository_analysis is not None
                else body.prompt.strip()
            )
            fig = FigureRow(
                org_id=ctx.org_id,
                project_id=project_id,
                prompt=figure_prompt,
                context_run_id=run.id if run else None,
                repository_analysis_id=repository_analysis.id
                if repository_analysis is not None
                else None,
                model=resolved_model,
                config={
                    "kind": body.kind,
                    "resolution": body.resolution,
                    "aspect_ratio": body.aspect_ratio,
                    "review_passes": body.review_passes,
                    **({"title": body.title.strip()} if body.title.strip() else {}),
                    "format_version": 2,
                    "pipeline": figure_pipeline(body.review_passes),
                    "active_stage": "",
                    "dataset_id": dataset.public_id if dataset else None,
                    "dataset_name": dataset.name if dataset else None,
                    **({"repository": repository_config} if repository_config else {}),
                    **(
                        {
                            "repository_grounding": persisted_repository_grounding,
                            "repository_provenance": repository_provenance,
                            "repository_grounding_sha256": repository_grounding_sha256,
                        }
                        if repository_grounding is not None
                        else {}
                    ),
                    **({"source": source_meta} if source_meta else {}),
                    **({"has_input_image": True} if source_image is not None else {}),
                    **(
                        {
                            "writer_document_id": writer_doc.public_id,
                            "writer_message_id": body.writer_message_id,
                        }
                        if writer_doc is not None
                        else {}
                    ),
                },
            )
            session.add(fig)
            session.flush()
            try:
                cost_action = begin_ai_action(
                    session,
                    org,
                    action="figure",
                    resource_type="figure",
                    resource_id=fig.id,
                    run_id=run.id if run else None,
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            figure_config = dict(fig.config or {})
            figure_config["cost_action_id"] = cost_action.action_id
            fig.config = figure_config
            if project is not None:
                _project_event(session, project, ctx, "figure_added", {"figure_id": fig.id})
            payload = _figure_json(fig, run)
            resolved_id = fig.id
        if source_image is not None:
            _figure_input_file(resolved_id).write_bytes(source_image)
        enqueue_job(background, _execute_figure, resolved_id, queue_org_id=ctx.org_id)
        return payload

    @router.get("/figures")
    def list_figures(
        limit: int = 200, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            org = session.get(Org, ctx.org_id)
            assert org is not None
            rows = list(
                session.scalars(
                    select(FigureRow)
                    .where(FigureRow.org_id == ctx.org_id)
                    .order_by(FigureRow.id.desc())
                    .limit(max(1, min(limit, 500)))
                ).all()
            )
            rows.sort(key=lambda row: bool((row.config or {}).get("is_example")))
            for row in rows:
                _expire_stalled_figure(row)
            run_ids = {row.context_run_id for row in rows if row.context_run_id}
            runs_by_id = (
                {
                    run.id: run
                    for run in session.scalars(select(Run).where(Run.id.in_(run_ids))).all()
                }
                if run_ids
                else {}
            )
            return [_figure_json(row, runs_by_id.get(row.context_run_id or -1)) for row in rows]

    @router.get("/figures/{figure_id}")
    def get_figure(figure_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            fig = _owned_figure(session, figure_id, ctx)
            _expire_stalled_figure(fig)
            run = session.get(Run, fig.context_run_id) if fig.context_run_id else None
            return _figure_json(fig, run)

    @router.get("/figures/{figure_id}/image")
    def figure_image(figure_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        with db_session() as session:
            fig = _owned_figure(session, figure_id, ctx)
            path = _figure_path(fig.id)
            if not path.exists():
                raise HTTPException(404, "no image yet")
            blob = _figure_bytes(fig)
        return Response(content=blob, media_type="image/png")

    @router.get("/figures/{figure_id}/source")
    def figure_source(figure_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        """Export a human-readable provenance sidecar for a saved figure."""
        with db_session() as session:
            fig = _owned_figure(session, figure_id, ctx)
            config = dict(fig.config or {})
            repository = dict(config.get("repository") or {})
            if repository:
                grounding = dict(config.get("repository_grounding") or {})
                provenance = dict(config.get("repository_provenance") or {})
                provenance_repository = dict(provenance.get("repository") or {})
                provenance_grounding = dict(provenance.get("grounding") or {})
                grounding_json = json.dumps(
                    provenance, ensure_ascii=False, sort_keys=True, indent=2
                )
                computed_grounding_hash = grounding_sha256(provenance)
                stored_grounding_hash = str(config.get("repository_grounding_sha256") or "")
                if (
                    provenance.get("contract_version") != 1
                    or not provenance_repository
                    or (not provenance_grounding)
                    or (not stored_grounding_hash)
                    or (not secrets.compare_digest(stored_grounding_hash, computed_grounding_hash))
                    or (
                        not secrets.compare_digest(
                            grounding_sha256(repository),
                            grounding_sha256(provenance_repository),
                        )
                    )
                    or (
                        not secrets.compare_digest(
                            grounding_sha256(grounding),
                            grounding_sha256(provenance_grounding),
                        )
                    )
                ):
                    raise HTTPException(
                        409,
                        "repository provenance snapshot failed integrity validation",
                    )
                repository = provenance_repository
                if repository.get("repository_access") == "private":
                    allowed_private_fields = {
                        "repository_access",
                        "diagram_kind",
                        "verification_status",
                        "spec_node_count",
                        "spec_edge_count",
                    }
                    if set(repository) - allowed_private_fields:
                        raise HTTPException(
                            409,
                            "private repository provenance contains forbidden identity fields",
                        )
                    lines = [
                        "Repository source: Private GitHub repository",
                        f"Diagram kind: {repository.get('diagram_kind', '')}",
                        f"Canonical spec nodes: {repository.get('spec_node_count', '')}",
                        f"Canonical spec edges: {repository.get('spec_edge_count', '')}",
                        "Verification status: styled_variant",
                        "This generative PNG is a styled variant derived from a secret-screened private repository analysis.",
                        "No raw source code or private repository locator is included.",
                    ]
                else:
                    lines = [
                        f"Repository: {repository.get('repository_url', '')}",
                        f"Owner: {repository.get('owner', '')}",
                        f"Name: {repository.get('name', '')}",
                        f"Commit: {repository.get('commit_sha', '')}",
                        f"Archive SHA-256: {repository.get('archive_sha256', '')}",
                        f"Ref at analysis time: {repository.get('ref', '')}",
                        f"Subpath: {repository.get('subpath', '')}",
                        f"Diagram kind: {repository.get('diagram_kind', '')}",
                        f"Canonical spec nodes: {repository.get('spec_node_count', '')}",
                        f"Canonical spec edges: {repository.get('spec_edge_count', '')}",
                        "Verification status: styled_variant",
                        "This generative PNG is a styled variant. Verify its topology and labels against the canonical evidence-backed DiagramSpec before use.",
                        "Public visibility of the repository was not interpreted as a license grant by SixSentences_.",
                        f"Grounding snapshot SHA-256: {computed_grounding_hash}",
                        "Canonical evidence-backed DiagramSpec snapshot (JSON):",
                        grounding_json,
                    ]
            else:
                source = dict(config.get("source") or {})
                if not source:
                    raise HTTPException(404, "this figure has no source provenance")
                lines = [
                    f"Paper: {source.get('paper_title', '')}",
                    f"Page: {source.get('page', '')}",
                    f"Caption: {source.get('caption', '')}",
                    f"DOI: {source.get('doi', '')}",
                    f"URL: {source.get('url', '')}",
                    f"License: {source.get('license', '')}",
                    "Saved with SixSentences_ from the cited source PDF.",
                ]
        return Response(
            "\n".join(lines) + "\n",
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="figure-{figure_id}-source.txt"'
            },
        )

    @router.patch("/figures/{figure_id}")
    def update_figure(
        figure_id: str, body: FigureUpdate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Rename a figure or move it between tenant-owned projects."""
        with db_session() as session:
            fig = _owned_figure(session, figure_id, ctx)
            if body.title is not None:
                config = dict(fig.config or {})
                title = body.title.strip()
                if title:
                    config["title"] = title
                else:
                    config.pop("title", None)
                fig.config = config
            if "project_id" in body.model_fields_set:
                if body.project_id is not None:
                    _owned_project(session, body.project_id, ctx)
                fig.project_id = body.project_id
            session.flush()
            run = session.get(Run, fig.context_run_id) if fig.context_run_id else None
            return _figure_json(fig, run)

    @router.delete("/figures/{figure_id}")
    def delete_figure(
        figure_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            fig = _owned_figure(session, figure_id, ctx)
            if fig.status == "pending":
                raise HTTPException(409, "wait for rendering to finish before deleting")
            resolved_id = fig.id
            _finish_resource_actions(session, "figure", resolved_id)
            session.delete(fig)
        _figure_path(resolved_id).unlink(missing_ok=True)
        _figure_input_file(resolved_id).unlink(missing_ok=True)
        return {"ok": True}

    @router.post("/figures/{figure_id}/attach")
    def attach_figure(
        figure_id: str, body: FigureAttach, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Hand a rendered figure to a Writer document as an asset, so it
        joins every compile and \\includegraphics{...} just works."""
        with db_session() as session:
            fig = _owned_figure(session, figure_id, ctx)
            if fig.status != "ok":
                raise HTTPException(409, "the figure is not rendered yet")
            doc = _owned_writer_doc(session, body.document_id, ctx, minimum="editor")
            blob = _figure_bytes(fig)
            title = str((fig.config or {}).get("title") or "") or fig.prompt
            public_id = fig.public_id
            resolved_doc = doc.id
            doc_public = doc.public_id
            base = _asset_slug(title) or f"figure-{public_id}"
            filename = f"{base}.png"
            counter = 2
            while True:
                existing = session.scalar(
                    select(WriterAssetRow).where(
                        WriterAssetRow.document_id == doc.id,
                        WriterAssetRow.filename == filename,
                    )
                )
                if existing is None:
                    break
                current = _writer_assets_dir(doc.id) / filename
                if current.exists() and current.read_bytes() == blob:
                    break
                filename = f"{base}-{counter}.png"
                counter += 1
                if counter > 40:
                    filename = f"figure-{public_id}.png"
                    existing = session.scalar(
                        select(WriterAssetRow).where(
                            WriterAssetRow.document_id == doc.id,
                            WriterAssetRow.filename == filename,
                        )
                    )
                    break
            if existing is None:
                existing = WriterAssetRow(org_id=ctx.org_id, document_id=doc.id, filename=filename)
                session.add(existing)
            existing.byte_size = len(blob)
            existing.text_content = None
            config = dict(fig.config or {})
            attachments = dict(config.get("writer_attachments") or {})
            attachments[doc.public_id] = filename
            config["writer_attachments"] = attachments
            fig.config = config
            session.flush()
        (_writer_assets_dir(resolved_doc) / filename).write_bytes(blob)
        return {
            "filename": filename,
            "document_public_id": doc_public,
            "byte_size": len(blob),
        }

    return router

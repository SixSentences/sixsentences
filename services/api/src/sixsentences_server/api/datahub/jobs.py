"""Data Hub service: jobs helpers."""

import contextlib
import json
import logging
import secrets
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import select

from sixsentences_server.api.datahub.helpers import (
    _REPOSITORY_FIGURE_STYLE_BRIEF,
    _figure_input_file,
    _private_downstream_repository_values,
    _repository_analysis_cancelled,
    _repository_analysis_stop_requested,
    _repository_provenance_envelope,
    _terminalize_repository_analysis_if_disabled,
)
from sixsentences_server.api.shared.models import _scoped_action_pool
from sixsentences_server.config import get_settings
from sixsentences_server.core.credentials import CredentialError, decrypt_credential
from sixsentences_server.core.db import (
    FigureRow,
    Org,
    RepositoryAnalysisRow,
    RepositoryConnectionRow,
    ResearchDatasetRow,
    Run,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    check_action_cost,
    check_storage_available,
    finish_ai_action,
    record_provider_cost,
)
from sixsentences_server.figures.service import (
    FigureGenerationError,
    advance_figure_pipeline,
    build_grounding,
    render_figure,
)
from sixsentences_server.llm.base import LLMCancelledError, LLMConfigError
from sixsentences_server.reporting.exports import works_for_run
from sixsentences_server.repositories.analyze import analyze_repository_archive
from sixsentences_server.repositories.ingest import (
    RepositoryIngestError,
    RepositoryScopeError,
    download_github_archive,
    github_repository_record,
    inspect_repository_archive,
    parse_public_github_repository,
    resolve_github_ref,
)
from sixsentences_server.repositories.schemas import (
    grounding_sha256,
    validated_provenance_snapshot,
    validated_renderer_context,
)
from sixsentences_server.research_data import dataset_context


def _execute_repository_analysis(analysis_id: int) -> None:
    """Fetch, inventory and analyze one immutable GitHub snapshot."""
    if _terminalize_repository_analysis_if_disabled(analysis_id) or _repository_analysis_cancelled(
        analysis_id
    ):
        return
    now = datetime.now(UTC)
    with db_session() as session:
        preview = session.get(RepositoryAnalysisRow, analysis_id)
        if preview is None:
            return
        repository_access = preview.repository_access
        repository_connection_id = preview.repository_connection_id
        access_token = ""
        expected_github_repository_id: int | None = None
        expected_repository_url = preview.repository_url
        expected_repository_visibility = ""
        if repository_access == "private":
            connection = (
                session.scalar(
                    select(RepositoryConnectionRow)
                    .where(
                        RepositoryConnectionRow.id == repository_connection_id,
                        RepositoryConnectionRow.org_id == preview.org_id,
                        RepositoryConnectionRow.creator_user_id == preview.creator_user_id,
                    )
                    .with_for_update()
                )
                if repository_connection_id is not None
                else None
            )
            if connection is None:
                row = session.scalar(
                    select(RepositoryAnalysisRow)
                    .where(RepositoryAnalysisRow.id == analysis_id)
                    .with_for_update()
                )
                if row is not None and row.status in {
                    "queued",
                    "fetching",
                    "analyzing",
                }:
                    row.status = "cancelled"
                    row.cancel_requested = True
                    row.error = "Repository connection is no longer available."
                    row.error_code = "repository_connection_revoked"
                    row.finished_at = now
                    row.updated_at = now
                    finish_ai_action(session, row.action_id, status="cancelled")
                return
            try:
                credential_payload = json.loads(decrypt_credential(connection.credential_encrypted))
                if (
                    not isinstance(credential_payload, dict)
                    or credential_payload.get("version") != 1
                    or credential_payload.get("org_id") != connection.org_id
                    or (credential_payload.get("creator_user_id") != connection.creator_user_id)
                    or (
                        credential_payload.get("github_repository_id")
                        != connection.github_repository_id
                    )
                    or (not isinstance(credential_payload.get("access_token"), str))
                ):
                    raise CredentialError("repository credential binding is invalid")
                access_token = str(credential_payload["access_token"])
                credential_payload = {}
            except (CredentialError, TypeError, ValueError, json.JSONDecodeError):
                row = session.scalar(
                    select(RepositoryAnalysisRow)
                    .where(RepositoryAnalysisRow.id == analysis_id)
                    .with_for_update()
                )
                if row is not None and row.status in {
                    "queued",
                    "fetching",
                    "analyzing",
                }:
                    row.status = "error"
                    row.error = "Encrypted repository credentials are unavailable."
                    row.error_code = "repository_credentials_unavailable"
                    row.finished_at = now
                    row.updated_at = now
                    finish_ai_action(session, row.action_id, status="failed")
                return
            expected_github_repository_id = connection.github_repository_id
            expected_repository_url = connection.repository_url
            expected_repository_visibility = connection.repository_visibility
            connection.last_used_at = now
            connection.updated_at = now
        row = session.scalar(
            select(RepositoryAnalysisRow)
            .where(RepositoryAnalysisRow.id == analysis_id)
            .with_for_update()
        )
        if row is None:
            return
        if row.status not in {"queued", "fetching", "analyzing"}:
            return
        if not row.rights_confirmed or row.rights_confirmed_at is None:
            row.status = "error"
            row.error_code = "repository_rights_not_confirmed"
            row.error = "Repository analysis requires explicit authorization."
            row.finished_at = now
            finish_ai_action(session, row.action_id, status="failed")
            return
        if row.status != "analyzing":
            row.status = "fetching"
        row.started_at = row.started_at or now
        row.updated_at = now
        repository_url = row.repository_url
        requested_ref = row.ref
        subpath = row.subpath
        goal = row.goal
        diagram_kind = cast(Any, row.diagram_kind)
        language = cast(Any, row.language)
        repository_name = (
            row.name
            if repository_access == "public"
            else "Privates Repository"
            if language == "de"
            else "Private repository"
        )
        stored_ref = row.ref
        stored_commit_sha = row.commit_sha
        action_id = row.action_id
        base_credits = row.base_credits
        org_id = row.org_id
    try:
        repository = parse_public_github_repository(repository_url)
        if repository_access == "private":
            record = github_repository_record(
                repository,
                access_token=access_token,
                cancel_check=lambda: _repository_analysis_stop_requested(analysis_id),
            )
            if (
                int(record["id"]) != expected_github_repository_id
                or str(record["repository_url"]).casefold() != expected_repository_url.casefold()
                or str(record["visibility"]) != expected_repository_visibility
            ):
                raise RepositoryIngestError(
                    "GitHub repository identity changed.",
                    code="repository_identity_changed",
                )
        if stored_commit_sha:
            actual_ref = stored_ref
            commit_sha = stored_commit_sha
        elif repository_access == "private":
            actual_ref, commit_sha = resolve_github_ref(
                repository,
                requested_ref or None,
                access_token=access_token,
                cancel_check=lambda: _repository_analysis_stop_requested(analysis_id),
            )
        else:
            actual_ref, commit_sha = resolve_github_ref(repository, requested_ref or None)
        if not stored_commit_sha:
            with db_session() as session:
                row = session.scalar(
                    select(RepositoryAnalysisRow)
                    .where(RepositoryAnalysisRow.id == analysis_id)
                    .with_for_update()
                )
                if row is None or row.status == "cancelled" or row.cancel_requested:
                    return
                row.ref = actual_ref
                row.commit_sha = commit_sha
                row.updated_at = datetime.now(UTC)
        if _terminalize_repository_analysis_if_disabled(
            analysis_id
        ) or _repository_analysis_cancelled(analysis_id):
            return
        if repository_access == "private":
            archive_blob = download_github_archive(
                repository,
                commit_sha,
                access_token=access_token,
                cancel_check=lambda: _repository_analysis_stop_requested(analysis_id),
            )
        else:
            archive_blob = download_github_archive(repository, commit_sha)
        if _terminalize_repository_analysis_if_disabled(
            analysis_id
        ) or _repository_analysis_cancelled(analysis_id):
            return
        archive = inspect_repository_archive(archive_blob, subpath=subpath)
        access_token = ""
    except RepositoryScopeError as exc:
        access_token = ""
        with db_session() as session:
            row = session.scalar(
                select(RepositoryAnalysisRow)
                .where(RepositoryAnalysisRow.id == analysis_id)
                .with_for_update()
            )
            if row is None or row.status not in {"queued", "fetching", "analyzing"}:
                return
            row.status = "needs_scope"
            row.error = str(exc)
            row.error_code = exc.code
            row.manifest = list(exc.manifest)
            row.coverage = exc.coverage.model_dump() if exc.coverage is not None else {}
            row.finished_at = datetime.now(UTC)
            row.updated_at = row.finished_at
            finish_ai_action(session, row.action_id, status="cancelled")
        return
    except RepositoryIngestError as exc:
        access_token = ""
        with db_session() as session:
            row = session.scalar(
                select(RepositoryAnalysisRow)
                .where(RepositoryAnalysisRow.id == analysis_id)
                .with_for_update()
            )
            if row is None or row.status not in {"queued", "fetching", "analyzing"}:
                return
            row.status = "error"
            row.error = str(exc)
            row.error_code = exc.code
            row.finished_at = datetime.now(UTC)
            row.updated_at = row.finished_at
            finish_ai_action(session, row.action_id, status="failed")
        return
    except Exception:
        access_token = ""
        logging.getLogger(__name__).exception(
            "repository snapshot fetch failed analysis=%s", analysis_id
        )
        with db_session() as session:
            row = session.scalar(
                select(RepositoryAnalysisRow)
                .where(RepositoryAnalysisRow.id == analysis_id)
                .with_for_update()
            )
            if row is None or row.status not in {"queued", "fetching", "analyzing"}:
                return
            row.status = "error"
            row.error = "The repository could not be fetched safely."
            row.error_code = "repository_fetch_failed"
            row.finished_at = datetime.now(UTC)
            row.updated_at = row.finished_at
            finish_ai_action(session, row.action_id, status="failed")
        return
    try:
        if _terminalize_repository_analysis_if_disabled(
            analysis_id
        ) or _repository_analysis_cancelled(analysis_id):
            return
        with db_session() as session:
            row = session.scalar(
                select(RepositoryAnalysisRow)
                .where(RepositoryAnalysisRow.id == analysis_id)
                .with_for_update()
            )
            if row is None or row.status == "cancelled" or row.cancel_requested:
                return
            row.ref = actual_ref
            row.commit_sha = commit_sha
            row.archive_sha256 = archive.archive_sha256
            row.manifest = archive.manifest
            row.coverage = archive.coverage.model_dump()
            row.status = "analyzing"
            row.updated_at = datetime.now(UTC)
        with db_session() as action_session:
            org = action_session.get(Org, org_id)
            assert org is not None
            with _scoped_action_pool(
                action_session,
                org,
                action="repository_analysis",
                resource_type="repository_analysis",
                resource_id=analysis_id,
                action_id=action_id,
                reserve_credits=base_credits,
                force_isolated_usage=True,
            ) as pool:
                pool.cancel_check = lambda: _repository_analysis_stop_requested(analysis_id)
                result = analyze_repository_archive(
                    archive,
                    repository_name=repository_name,
                    goal=goal,
                    diagram_kind=diagram_kind,
                    language=language,
                    pool=cast(Any, pool),
                    opaque_provider_ids=repository_access == "private",
                )
                if _repository_analysis_stop_requested(analysis_id):
                    raise LLMCancelledError("repository analysis cancelled")
                result_row = action_session.scalar(
                    select(RepositoryAnalysisRow)
                    .where(RepositoryAnalysisRow.id == analysis_id)
                    .with_for_update()
                )
                if (
                    result_row is None
                    or result_row.status != "analyzing"
                    or result_row.cancel_requested
                ):
                    raise LLMCancelledError("repository analysis cancelled")
                result_row.coverage = result.coverage.model_dump()
                result_row.evidence = [record.model_dump() for record in result.evidence]
                result_row.diagram_spec = result.diagram_spec.model_dump()
                result_row.analysis_metadata = result.metadata
                result_row.status = "ready"
                result_row.error = ""
                result_row.error_code = ""
                result_row.finished_at = datetime.now(UTC)
                result_row.updated_at = result_row.finished_at
    except LLMCancelledError:
        if _terminalize_repository_analysis_if_disabled(analysis_id):
            return
        with db_session() as session:
            row = session.scalar(
                select(RepositoryAnalysisRow)
                .where(RepositoryAnalysisRow.id == analysis_id)
                .with_for_update()
            )
            if row is not None and row.status in {"queued", "fetching", "analyzing"}:
                row.status = "cancelled"
                row.cancel_requested = True
                row.error = ""
                row.error_code = ""
                row.finished_at = datetime.now(UTC)
                row.updated_at = row.finished_at
    except (EntitlementError, LLMConfigError) as exc:
        with db_session() as session:
            row = session.scalar(
                select(RepositoryAnalysisRow)
                .where(RepositoryAnalysisRow.id == analysis_id)
                .with_for_update()
            )
            if row is None or row.status not in {"queued", "fetching", "analyzing"}:
                return
            row.status = "error"
            row.error = "The repository analysis model is not available right now."
            row.error_code = "repository_model_unavailable"
            row.finished_at = datetime.now(UTC)
            row.updated_at = row.finished_at
            finish_ai_action(session, row.action_id, status="failed")
        logging.getLogger(__name__).info(
            "repository analysis unavailable analysis=%s type=%s",
            analysis_id,
            type(exc).__name__,
        )
    except Exception:
        logging.getLogger(__name__).exception("repository analysis failed analysis=%s", analysis_id)
        with db_session() as session:
            row = session.scalar(
                select(RepositoryAnalysisRow)
                .where(RepositoryAnalysisRow.id == analysis_id)
                .with_for_update()
            )
            if row is None or row.status not in {"queued", "fetching", "analyzing"}:
                return
            row.status = "error"
            row.error = "The repository could not be analyzed safely."
            row.error_code = "repository_analysis_failed"
            row.finished_at = datetime.now(UTC)
            row.updated_at = row.finished_at
            finish_ai_action(session, row.action_id, status="failed")


def _execute_figure(figure_id: int) -> None:
    """Background task: render a scientific figure with the configured image
    model and persist the outcome (status, PNG on disk)."""
    settings = get_settings()
    provider = "google" if settings.gemini_enabled else ""
    api_key = settings.gemini_egress_api_key
    prompt = ""
    render_prompt = ""
    model = ""
    context: str | None = None
    with db_session() as session:
        fig = session.get(FigureRow, figure_id)
        if fig is None:
            return
        if fig.status != "pending":
            return
        prompt = fig.prompt
        render_prompt = prompt
        model = (fig.model or settings.figure_model).removeprefix("google/")
        fig.model = model
        config = dict(fig.config or {})
        action_id = str(config.get("cost_action_id") or "")
        if not action_id:
            fig.status = "error"
            fig.error = "This render has no active cost authorization. Start it again."
            return
        repository_config = dict(config.get("repository") or {})
        if repository_config and fig.repository_analysis_id is None:
            fig.status = "error"
            fig.error = "The evidence-backed repository analysis is no longer available."
            finish_ai_action(session, action_id, status="failed")
            return
        if fig.repository_analysis_id is not None:
            repository_analysis = session.get(RepositoryAnalysisRow, fig.repository_analysis_id)
            if (
                repository_analysis is None
                or repository_analysis.org_id != fig.org_id
                or repository_analysis.status != "ready"
                or (
                    repository_config.get("repository_access")
                    != repository_analysis.repository_access
                )
                or (
                    repository_analysis.repository_access == "public"
                    and (
                        repository_config.get("analysis_id") != repository_analysis.public_id
                        or repository_config.get("commit_sha") != repository_analysis.commit_sha
                    )
                )
            ):
                fig.status = "error"
                fig.error = "The evidence-backed repository analysis is no longer available."
                finish_ai_action(session, action_id, status="failed")
                return
            try:
                downstream_spec, downstream_evidence = _private_downstream_repository_values(
                    repository_analysis
                )
                context = validated_renderer_context(
                    downstream_spec,
                    downstream_evidence,
                    opaque_ids=repository_analysis.repository_access == "private",
                )
                current_grounding = validated_provenance_snapshot(
                    dict(repository_analysis.diagram_spec or {}),
                    list(repository_analysis.evidence or []),
                )
                current_provenance = _repository_provenance_envelope(
                    repository_analysis, current_grounding
                )
            except (TypeError, ValueError):
                fig.status = "error"
                fig.error = "The repository DiagramSpec failed evidence validation."
                finish_ai_action(session, action_id, status="failed")
                return
            expected_grounding_hash = str(config.get("repository_grounding_sha256") or "")
            stored_grounding = dict(config.get("repository_grounding") or {})
            stored_provenance = dict(config.get("repository_provenance") or {})
            stored_repository = dict(config.get("repository") or {})
            if (
                not expected_grounding_hash
                or not stored_provenance
                or (
                    not secrets.compare_digest(
                        expected_grounding_hash, grounding_sha256(current_provenance)
                    )
                )
                or (
                    not secrets.compare_digest(
                        expected_grounding_hash, grounding_sha256(stored_provenance)
                    )
                )
                or (
                    not secrets.compare_digest(
                        grounding_sha256(stored_grounding),
                        grounding_sha256(dict(stored_provenance.get("grounding") or {})),
                    )
                )
                or (
                    not secrets.compare_digest(
                        grounding_sha256(stored_repository),
                        grounding_sha256(dict(stored_provenance.get("repository") or {})),
                    )
                )
            ):
                fig.status = "error"
                fig.error = "The repository grounding snapshot no longer matches its evidence."
                finish_ai_action(session, action_id, status="failed")
                return
            render_prompt = _REPOSITORY_FIGURE_STYLE_BRIEF
        elif fig.context_run_id:
            run = session.get(Run, fig.context_run_id)
            if run is not None:
                titles = [
                    work.title
                    for work in works_for_run(
                        session, run.id, included_only=True, org_id=fig.org_id
                    )
                ]
                context = build_grounding(run.question, run.prisma or {}, titles)
        dataset_id = str(config.get("dataset_id") or "")
        if dataset_id:
            dataset = session.scalar(
                select(ResearchDatasetRow).where(
                    ResearchDatasetRow.public_id == dataset_id,
                    ResearchDatasetRow.org_id == fig.org_id,
                )
            )
            if dataset is not None:
                data_grounding = dataset_context(
                    dataset.name,
                    dataset.description,
                    dataset.provenance,
                    dict(dataset.profile or {}),
                )
                context = "\n\n".join(value for value in (context, data_grounding) if value)

    def update_stage(stage_id: str, status: str, detail: str | None = None) -> None:
        """Persist one actual planner/render/review transition for polling UIs."""
        with db_session() as progress_session:
            progress = progress_session.get(FigureRow, figure_id)
            if progress is None:
                return
            progress_config = dict(progress.config or {})
            stages = advance_figure_pipeline(
                list(progress_config.get("pipeline", [])), stage_id, status, detail
            )
            progress_config["pipeline"] = stages
            active_stage = str(progress_config.get("active_stage") or "")
            if status == "running":
                active_stage = stage_id
            elif active_stage == stage_id:
                active_stage = ""
            progress_config["active_stage"] = active_stage
            progress.config = progress_config

    def fail_active_stage(detail: str) -> None:
        with db_session() as progress_session:
            progress = progress_session.get(FigureRow, figure_id)
            active = str((progress.config or {}).get("active_stage") or "") if progress else ""
        if active:
            update_stage(active, "failed", detail)

    source_image: bytes | None = None
    if config.get("has_input_image"):
        with contextlib.suppress(OSError):
            source_image = _figure_input_file(figure_id).read_bytes()

    def before_provider_request(projected_cost_usd: float) -> None:
        if not action_id:
            return
        with db_session() as cost_session:
            check_action_cost(cost_session, action_id, projected_cost_usd)

    def record_cost(task: str, billed_model: str, cost_usd: float, source: str) -> None:
        if not action_id:
            return
        with db_session() as cost_session:
            current = cost_session.get(FigureRow, figure_id)
            if current is None:
                return
            record_provider_cost(
                cost_session,
                org_id=current.org_id,
                action_id=action_id,
                resource_type="figure",
                resource_id=figure_id,
                run_id=current.context_run_id,
                task=task,
                provider=provider,
                model=billed_model,
                cost_usd=cost_usd,
                cost_source=source,
            )

    try:
        try:
            image = render_figure(
                render_prompt,
                api_key=api_key,
                model=model,
                context=context,
                provider=provider,
                resolution=str(config.get("resolution", "2k")),
                aspect_ratio=str(config.get("aspect_ratio", "4:3")),
                kind=str(config.get("kind", "method")),
                review_passes=int(config.get("review_passes", 1)),
                on_stage=update_stage,
                source_image=source_image,
                before_request=before_provider_request,
                on_cost=record_cost,
            )
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
            before_provider_request(0.35)
            image = render_figure(
                render_prompt,
                api_key=api_key,
                model=model,
                context=context,
                provider=provider,
            )
            record_cost("figure_render", model, 0.35, "catalog")
            update_stage("brief", "completed", "Rendered by a compatible adapter")
            update_stage("render", "completed")
            for pass_index in range(1, int(config.get("review_passes", 1)) + 1):
                update_stage(f"review_{pass_index}", "skipped")
                update_stage(f"refine_{pass_index}", "skipped")
    except FigureGenerationError as exc:
        logging.getLogger(__name__).warning(
            "figure %s generation failed (%s)", figure_id, type(exc).__name__
        )
        public_error = "Figure generation could not be completed. Please try again."
        fail_active_stage(public_error)
        with db_session() as session:
            fig = session.get(FigureRow, figure_id)
            if fig is not None:
                fig.status = "error"
                fig.error = public_error
                if action_id:
                    finish_ai_action(session, action_id, status="failed")
        return
    except EntitlementError as exc:
        logging.getLogger(__name__).info(
            "figure %s paused by entitlement guard (%s)", figure_id, type(exc).__name__
        )
        public_error = "This figure paused because the workspace does not have enough AI capacity."
        fail_active_stage(public_error)
        with db_session() as session:
            fig = session.get(FigureRow, figure_id)
            if fig is not None:
                fig.status = "error"
                fig.error = public_error
                if action_id:
                    finish_ai_action(session, action_id, status="paused")
        return
    except Exception:
        logging.getLogger(__name__).exception("figure %s failed", figure_id)
        fail_active_stage("Figure generation stopped unexpectedly")
        with db_session() as session:
            fig = session.get(FigureRow, figure_id)
            if fig is not None:
                fig.status = "error"
                fig.error = "figure generation failed unexpectedly; try again"
                if action_id:
                    finish_ai_action(session, action_id, status="failed")
        return
    with db_session() as session:
        fig = session.get(FigureRow, figure_id)
        if fig is None:
            return
        current_config = dict(fig.config or {})
        if fig.status != "pending" or (
            current_config.get("repository") and fig.repository_analysis_id is None
        ):
            return
        org = session.get(Org, fig.org_id)
        assert org is not None
        try:
            check_storage_available(session, org, len(image))
        except EntitlementError as exc:
            fig.status = "error"
            fig.error = str(exc)
            return
    directory = settings.data_dir / "figures"
    directory.mkdir(parents=True, exist_ok=True)
    output_path = directory / f"{figure_id}.png"
    output_path.write_bytes(image)
    with db_session() as session:
        fig = session.scalar(select(FigureRow).where(FigureRow.id == figure_id).with_for_update())
        if (
            fig is None
            or fig.status != "pending"
            or ((fig.config or {}).get("repository") and fig.repository_analysis_id is None)
        ):
            output_path.unlink(missing_ok=True)
            return
        fig.status = "ok"
        fig.error = ""
        fig.byte_size = len(image)
        final_config = dict(fig.config or {})
        final_config["active_stage"] = ""
        fig.config = final_config
        if action_id:
            finish_ai_action(session, action_id)

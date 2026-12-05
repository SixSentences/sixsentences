"""Writing service: edits routes (8 operations under /writer)."""

import hashlib
import json
import re
import shutil
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.entitlements import _http_402, _require_storage
from sixsentences_server.api.shared.models import _scoped_action_pool
from sixsentences_server.api.shared.writer import (
    _owned_writer_doc,
    _repository_writer_compile_snapshot,
    _writer_assets_dir,
    _writer_project_files,
    _writer_role,
    _writer_sources,
    _writer_works,
)
from sixsentences_server.api.writing.helpers import (
    _create_project_snapshot,
    _load_template_project,
    _writer_citation_rows,
    _writer_conflict,
    _writer_json,
    _writer_sources_dir,
)
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    AnalysisRecipeRow,
    DatasetVersionRow,
    Org,
    Run,
    WriterAssetRow,
    WriterCollaboratorRow,
    WriterContributionRow,
    WriterDocumentRow,
    WriterFileRow,
    WriterInterviewContextRow,
    WriterMessageRow,
    WriterSnapshotRow,
    WriterSourceRow,
    WriterSurveyContextRow,
    WriterTemplateOriginRow,
    WriterTemplateRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    charge_credits,
    check_can_ask,
    check_capability,
    question_cost,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.jobs import enqueue_job
from sixsentences_server.llm.base import LLMConfigError
from sixsentences_server.llm.models import ai_unavailable_message
from sixsentences_server.writer.artifacts import build_disclosure, disclosure_tex
from sixsentences_server.writer.assistant import MAX_WRITER_EDITS
from sixsentences_server.writer.intelligence import audit_project
from sixsentences_server.writer.project_import import LatexProjectImportError, safe_project_path
from sixsentences_server.writer.retarget import RetargetResult, retarget_latex
from sixsentences_server.writer.service import TEMPLATES
from sixsentences_server.writer.slides import SlidesDraftError, draft_slides


class WriterRetargetRequest(BaseModel):
    template: str = Field(
        default="article",
        pattern="^(article|review|thesis|ieee|report|proposal|beamer|poster|abstract|blank)$",
    )
    template_id: int | None = None
    title: str = Field(default="", max_length=200)
    expected_revision: int | None = Field(default=None, ge=1)


class WriterEditProposal(BaseModel):
    path: str = Field(default="main.tex", min_length=1, max_length=300)
    find: str = Field(min_length=1, max_length=60000)
    replace: str = Field(default="", max_length=60000)


class WriterEditsApply(BaseModel):
    edits: list[WriterEditProposal] = Field(min_length=1, max_length=MAX_WRITER_EDITS)
    auto: bool = False
    message_id: int | None = None


class WriterEditReject(BaseModel):
    message_id: int = Field(ge=1)
    index: int = Field(ge=0, lt=MAX_WRITER_EDITS)


_WRITER_APPLY_RECEIPT_KIND = "ai_edit_application"


def _writer_edit_set_fingerprint(edits: Sequence[tuple[str, str, str]]) -> str:
    """Bind an apply receipt to one ordered, path-normalized edit set."""
    canonical = json.dumps(
        [{"path": path, "find": find, "replace": replace} for path, find, replace in edits],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _writer_events_contain_completed_edit_set(
    events: Sequence[Mapping[str, Any]], edits: Sequence[tuple[str, str, str]]
) -> bool:
    """Recognize receipts written by releases predating explicit apply rows."""
    expected_total = len(edits)
    matched_indexes: set[int] = set()
    for event in events:
        if not (
            event.get("event") == "change.completed"
            and event.get("tool") == "manuscript.apply_change"
        ):
            continue
        try:
            index = int(event.get("index") or 0)
            total = int(event.get("total") or 0)
        except (TypeError, ValueError):
            continue
        if total != expected_total or not 1 <= index <= expected_total:
            continue
        event_input = event.get("input")
        if not isinstance(event_input, Mapping):
            continue
        signature = (
            str(event_input.get("path") or ""),
            str(event.get("before") or ""),
            str(event.get("after") or ""),
        )
        if signature == edits[index - 1]:
            matched_indexes.add(index)
    return matched_indexes == set(range(1, expected_total + 1))


class WriterContributionEvents(BaseModel):
    """Client-reported applies for the transparency ledger (batched)."""

    events: list[dict[str, Any]] = Field(default_factory=list, max_length=20)


def _retarget_template(
    session: Session, ctx: AuthContext, body: WriterRetargetRequest
) -> tuple[str, str, list[tuple[str, str]], list[tuple[str, bytes]]]:
    if body.template_id is None:
        return (body.template, TEMPLATES[body.template], [], [])
    custom = session.get(WriterTemplateRow, body.template_id)
    if custom is None or custom.org_id != ctx.org_id:
        raise HTTPException(404, "template not found")
    origin = session.scalar(
        select(WriterTemplateOriginRow).where(WriterTemplateOriginRow.template_id == custom.id)
    )
    if origin is None:
        return (custom.name, custom.content, [], [])
    main, files, assets = _load_template_project(origin)
    return (custom.name, main, files, assets)


def _retarget_preview_payload(
    doc: WriterDocumentRow,
    template_name: str,
    transfer: RetargetResult,
    *,
    extra_files: int,
    assets: int,
    sources: int,
    collaborators: int,
    template_files: int = 0,
    template_assets: int = 0,
) -> dict[str, Any]:
    warnings = list(transfer.warnings)
    mapped = list(transfer.mapped)
    if extra_files:
        warnings.append(
            "Companion source files are copied unchanged; verify class-specific commands in those files."
        )
    if template_files or template_assets:
        mapped.append(
            f"Target package ({template_files} companion files, {template_assets} assets)"
        )
    if collaborators:
        mapped.append(f"{collaborators} collaborator role{('' if collaborators == 1 else 's')}")
    return {
        "source": {
            "id": doc.public_id,
            "title": doc.title,
            "revision": doc.revision,
        },
        "target_template": template_name,
        "suggested_title": f"{doc.title} · {template_name}",
        "content": transfer.content,
        "report": {
            "mapped": mapped,
            "warnings": warnings,
            "section_count": transfer.section_count,
            "citation_count": transfer.citation_count,
            "extra_files": extra_files,
            "assets": assets,
            "template_files": template_files,
            "template_assets": template_assets,
            "owned_sources": sources,
            "collaborators": collaborators,
            "original_preserved": True,
        },
    }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the edits routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/writer/{doc_id}/retarget/preview")
    def preview_writer_retarget(
        doc_id: str,
        body: WriterRetargetRequest,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Prepare a non-destructive submission-template transfer."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            if body.expected_revision is not None and body.expected_revision != doc.revision:
                raise _writer_conflict(
                    path="main.tex",
                    revision=doc.revision,
                    content=doc.content,
                    updated_by=doc.updated_by,
                )
            template_name, template_content, template_files, template_assets = _retarget_template(
                session, ctx, body
            )
            try:
                transfer = retarget_latex(doc.content, template_content)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            extra_files = session.scalar(
                select(func.count(WriterFileRow.id)).where(WriterFileRow.document_id == doc.id)
            )
            assets = session.scalar(
                select(func.count(WriterAssetRow.id)).where(WriterAssetRow.document_id == doc.id)
            )
            sources = session.scalar(
                select(func.count(WriterSourceRow.id)).where(WriterSourceRow.document_id == doc.id)
            )
            collaborators = session.scalar(
                select(func.count(WriterCollaboratorRow.id)).where(
                    WriterCollaboratorRow.document_id == doc.id
                )
            )
            return _retarget_preview_payload(
                doc,
                template_name,
                transfer,
                extra_files=int(extra_files or 0),
                assets=int(assets or 0),
                sources=int(sources or 0),
                collaborators=int(collaborators or 0),
                template_files=len(template_files),
                template_assets=len(template_assets),
            )

    @router.post("/writer/{doc_id}/retarget", status_code=201)
    def create_writer_retarget(
        doc_id: str,
        body: WriterRetargetRequest,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Create and compile a derived manuscript for a new venue.

        The source document, its versions and its compiled PDF are untouched.
        Research links, citations, assets and companion files are cloned into
        the new submission project.
        """
        from sixsentences_server.api.writing.jobs import _execute_writer_compile

        with db_session() as session:
            source = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            if body.expected_revision is not None and body.expected_revision != source.revision:
                raise _writer_conflict(
                    path="main.tex",
                    revision=source.revision,
                    content=source.content,
                    updated_by=source.updated_by,
                )
            template_name, template_content, template_files, template_assets = _retarget_template(
                session, ctx, body
            )
            try:
                transfer = retarget_latex(source.content, template_content)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            extra_files = session.scalars(
                select(WriterFileRow).where(WriterFileRow.document_id == source.id)
            ).all()
            assets = session.scalars(
                select(WriterAssetRow).where(WriterAssetRow.document_id == source.id)
            ).all()
            sources = session.scalars(
                select(WriterSourceRow).where(WriterSourceRow.document_id == source.id)
            ).all()
            collaborators = session.scalars(
                select(WriterCollaboratorRow).where(WriterCollaboratorRow.document_id == source.id)
            ).all()
            preview = _retarget_preview_payload(
                source,
                template_name,
                transfer,
                extra_files=len(extra_files),
                assets=len(assets),
                sources=len(sources),
                collaborators=len(collaborators),
                template_files=len(template_files),
                template_assets=len(template_assets),
            )
            target = WriterDocumentRow(
                org_id=source.org_id,
                created_by=source.created_by or ctx.user_id,
                updated_by=ctx.user_id,
                project_id=source.project_id,
                title=body.title.strip() or preview["suggested_title"],
                content=transfer.content,
                run_ids=list(source.run_ids or []),
                dataset_ids=list(source.dataset_ids or []),
                derived_from_document_id=source.id,
                target_template=template_name,
                retarget_report=preview["report"],
                compile_status="running",
            )
            session.add(target)
            session.flush()
            merged_files = {
                file_row.path: (file_row.content, file_row.updated_by) for file_row in extra_files
            }
            style_suffixes = {
                ".sty",
                ".cls",
                ".bst",
                ".bbx",
                ".cbx",
                ".lbx",
                ".def",
                ".cfg",
                ".clo",
                ".dtx",
                ".ins",
                ".ist",
            }
            for path, content in template_files:
                if path not in merged_files or PurePosixPath(path).suffix.lower() in style_suffixes:
                    merged_files[path] = (content, ctx.user_id)
            for path, (content, updated_by) in merged_files.items():
                session.add(
                    WriterFileRow(
                        org_id=target.org_id,
                        document_id=target.id,
                        path=path,
                        content=content,
                        updated_by=updated_by or ctx.user_id,
                    )
                )
            source_asset_names = {asset_row.filename for asset_row in assets}
            template_assets_to_write = [
                (filename, asset_content)
                for filename, asset_content in template_assets
                if filename not in source_asset_names
            ]
            _require_storage(
                session,
                ctx,
                sum(int(asset.byte_size or 0) for asset in assets)
                + sum(
                    (len(asset_content) for _filename, asset_content in template_assets_to_write)
                ),
            )
            for asset_row in assets:
                session.add(
                    WriterAssetRow(
                        org_id=target.org_id,
                        document_id=target.id,
                        filename=asset_row.filename,
                        byte_size=asset_row.byte_size,
                        text_content=asset_row.text_content,
                    )
                )
            for filename, asset_content in template_assets_to_write:
                session.add(
                    WriterAssetRow(
                        org_id=target.org_id,
                        document_id=target.id,
                        filename=filename,
                        byte_size=len(asset_content),
                    )
                )
            for source_row in sources:
                session.add(
                    WriterSourceRow(
                        org_id=target.org_id,
                        document_id=target.id,
                        filename=source_row.filename,
                        title=source_row.title,
                        authors=list(source_row.authors or []),
                        year=source_row.year,
                        doi=source_row.doi,
                        cite_key=source_row.cite_key,
                        bibtex=source_row.bibtex,
                        text_content=source_row.text_content,
                        byte_size=source_row.byte_size,
                    )
                )
            for collaborator_row in collaborators:
                if collaborator_row.user_id == target.created_by:
                    continue
                session.add(
                    WriterCollaboratorRow(
                        org_id=target.org_id,
                        document_id=target.id,
                        user_id=collaborator_row.user_id,
                        role=collaborator_row.role,
                        added_by=ctx.user_id,
                    )
                )
            for interview_context in session.scalars(
                select(WriterInterviewContextRow).where(
                    WriterInterviewContextRow.document_id == source.id
                )
            ).all():
                session.add(
                    WriterInterviewContextRow(
                        org_id=target.org_id,
                        document_id=target.id,
                        interview_id=interview_context.interview_id,
                        mode=interview_context.mode,
                        include_methodology=interview_context.include_methodology,
                    )
                )
            for survey_context in session.scalars(
                select(WriterSurveyContextRow).where(
                    WriterSurveyContextRow.document_id == source.id
                )
            ).all():
                session.add(
                    WriterSurveyContextRow(
                        org_id=target.org_id,
                        document_id=target.id,
                        survey_id=survey_context.survey_id,
                        mode=survey_context.mode,
                    )
                )
            _create_project_snapshot(
                session,
                target,
                f"retargeted from {source.title}",
                created_by=ctx.user_id,
            )
            target_id = target.id
            source_id = source.id
            target_access_role = _writer_role(session, target, ctx)
            assert target_access_role is not None
            payload = _writer_json(target, full=True, access_role=target_access_role)
        source_assets = _writer_assets_dir(source_id)
        target_assets = _writer_assets_dir(target_id)
        if source_assets.exists():
            for file_path in source_assets.rglob("*"):
                if not file_path.is_file():
                    continue
                destination = target_assets / file_path.relative_to(source_assets)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file_path, destination)
        for filename, asset_content in template_assets_to_write:
            destination = target_assets / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(asset_content)
        source_files = _writer_sources_dir(source_id)
        target_files = _writer_sources_dir(target_id)
        if source_files.exists():
            for file_path in source_files.rglob("*"):
                if not file_path.is_file():
                    continue
                destination = target_files / file_path.relative_to(source_files)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file_path, destination)
        enqueue_job(background, _execute_writer_compile, target_id, queue_org_id=ctx.org_id)
        return payload

    @router.post("/writer/{doc_id}/slides", status_code=201)
    def writer_create_slides(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Draft a beamer deck from the manuscript into a new writer document,
        linked to the same searches and datasets so citations carry over."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_capability(org, Capability.RESEARCH_STUDIO)
                plan = check_can_ask(
                    session,
                    org,
                    multiplier=1,
                    input_chars=len(doc.content or ""),
                    context_size=None,
                )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            parts = [doc.content or ""]
            for file_row in session.scalars(
                select(WriterFileRow).where(WriterFileRow.document_id == doc.id)
            ).all():
                parts.append(f"% --- {file_row.path} ---\n{file_row.content}")
            manuscript = "\n\n".join(parts)
            works = _writer_works(session, ctx, list(doc.run_ids or []))
            cite_keys = [row["key"] for row in _writer_citation_rows(works)] + [
                row.cite_key for row in _writer_sources(session, doc.id)
            ]
            figures = [
                row.filename
                for row in session.scalars(
                    select(WriterAssetRow).where(WriterAssetRow.document_id == doc.id)
                ).all()
            ]
            try:
                with _scoped_action_pool(
                    session,
                    org,
                    action="writer_slides",
                    resource_type="writer",
                    resource_id=doc.id,
                ) as pool:
                    deck = draft_slides(
                        pool,
                        title=doc.title,
                        manuscript=manuscript,
                        cite_keys=cite_keys,
                        figures=figures,
                    )
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            except LLMConfigError as exc:
                raise HTTPException(503, ai_unavailable_message()) from exc
            except SlidesDraftError as exc:
                raise HTTPException(502, str(exc)) from exc
            slides = WriterDocumentRow(
                org_id=ctx.org_id,
                project_id=doc.project_id,
                title=f"Slides: {doc.title}",
                content=deck,
                run_ids=list(doc.run_ids or []),
                dataset_ids=list(doc.dataset_ids or []),
                created_by=ctx.user_id,
                updated_by=ctx.user_id,
            )
            session.add(slides)
            session.flush()
            if figures:
                for row in session.scalars(
                    select(WriterAssetRow).where(WriterAssetRow.document_id == doc.id)
                ).all():
                    session.add(
                        WriterAssetRow(
                            org_id=ctx.org_id,
                            document_id=slides.id,
                            filename=row.filename,
                            byte_size=row.byte_size,
                            text_content=row.text_content,
                        )
                    )
            charge_credits(
                session,
                org,
                action="question",
                credits=question_cost(1, plan=plan, input_chars=len(manuscript), context_size=None),
                model="auto",
            )
            session.flush()
            payload = _writer_json(slides, full=False)
            asset_rows = session.scalars(
                select(WriterAssetRow).where(WriterAssetRow.document_id == doc.id)
            ).all()
            source_doc_id = doc.id
            slides_doc_id = slides.id
        if asset_rows:
            source_dir = _writer_assets_dir(source_doc_id)
            target_dir = _writer_assets_dir(slides_doc_id)
            target_dir.mkdir(parents=True, exist_ok=True)
            for row in asset_rows:
                blob = source_dir / row.filename
                if blob.exists():
                    (target_dir / row.filename).write_bytes(blob.read_bytes())
        return payload

    @router.post("/writer/{doc_id}/edits/apply")
    def apply_writer_edits(
        doc_id: str, body: WriterEditsApply, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Atomically apply valid, file-scoped assistant proposals.

        Anchors are rechecked server-side against the latest project, so a
        stale browser can never overwrite newer author text.
        """
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            locked_doc = session.scalar(
                select(WriterDocumentRow)
                .where(WriterDocumentRow.id == doc.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            assert locked_doc is not None
            doc = locked_doc
            if body.message_id is None:
                raise HTTPException(400, "an assistant proposal message is required")
            proposal_message = session.scalar(
                select(WriterMessageRow)
                .where(
                    WriterMessageRow.id == body.message_id,
                    WriterMessageRow.document_id == doc.id,
                    WriterMessageRow.org_id == ctx.org_id,
                    WriterMessageRow.role == "assistant",
                )
                .with_for_update()
            )
            if proposal_message is None:
                raise HTTPException(409, "the assistant proposal is unavailable")
            proposal_payload = dict(proposal_message.payload or {})
            repository_expected_writer_revision: int | None = None
            repository_compile_input_sha256: str | None = None
            private_repository_proposal = False
            if proposal_payload.get("source_kind") == "repository_prose":
                if proposal_payload.get("requires_manual_review") is not True:
                    raise HTTPException(409, "the repository proposal is invalid")
                if body.auto:
                    raise HTTPException(
                        409,
                        "this repository-grounded proposal requires explicit manual review",
                    )
                raw_expected_writer_revision = proposal_payload.get("expected_writer_revision")
                if not isinstance(raw_expected_writer_revision, int) or isinstance(
                    raw_expected_writer_revision, bool
                ):
                    raise HTTPException(409, "the repository proposal is invalid")
                repository_expected_writer_revision = raw_expected_writer_revision
                repository_metadata = proposal_payload.get("repository_prose")
                private_repository_proposal = (
                    isinstance(repository_metadata, Mapping)
                    and repository_metadata.get("repository_access") == "private"
                )
                raw_compile_input_sha256 = (
                    repository_metadata.get("compile_input_sha256")
                    if isinstance(repository_metadata, Mapping)
                    else None
                )
                if (
                    raw_compile_input_sha256 is None
                    and isinstance(repository_metadata, Mapping)
                    and (repository_metadata.get("repository_access") == "private")
                ):
                    private_receipt = session.scalar(
                        select(WriterContributionRow)
                        .where(
                            WriterContributionRow.org_id == ctx.org_id,
                            WriterContributionRow.document_id == doc.id,
                            WriterContributionRow.kind == "repository_prose_proposal",
                            WriterContributionRow.payload["message_id"].as_integer()
                            == proposal_message.id,
                            WriterContributionRow.payload["repository_access"].as_string()
                            == "private",
                        )
                        .order_by(WriterContributionRow.id.desc())
                    )
                    if private_receipt is not None:
                        raw_compile_input_sha256 = (private_receipt.payload or {}).get(
                            "compile_input_sha256"
                        )
                if (
                    not isinstance(raw_compile_input_sha256, str)
                    or re.fullmatch("[0-9a-f]{64}", raw_compile_input_sha256) is None
                ):
                    raise HTTPException(409, "the repository proposal is invalid")
                repository_compile_input_sha256 = raw_compile_input_sha256
            proposal_events = [
                dict(event)
                for event in proposal_payload.get("agent_events", [])
                if isinstance(event, Mapping)
            ]
            next_proposal_event_id = (
                max(
                    (
                        int(event.get("id") or 0)
                        for event in proposal_events
                        if str(event.get("id") or "").isdigit()
                    ),
                    default=0,
                )
                + 1
            )
            proposal_turn_id = next(
                (
                    str(event.get("turn_id") or "")
                    for event in reversed(proposal_events)
                    if str(event.get("turn_id") or "")
                ),
                "",
            )
            proposal_verification = proposal_payload.get("verification")
            verification_status = (
                str(proposal_verification.get("status") or "").casefold()
                if isinstance(proposal_verification, Mapping)
                else ""
            )
            if verification_status == "failed":
                raise HTTPException(409, "the assistant proposal failed manuscript verification")
            if verification_status != "passed":
                raise HTTPException(
                    409,
                    "the assistant proposal has no successful manuscript verification",
                )
            raw_proposal_decisions = proposal_payload.get("edit_decisions")
            proposal_decisions = {
                str(key): str(value)
                for key, value in (
                    raw_proposal_decisions.items()
                    if isinstance(raw_proposal_decisions, Mapping)
                    else ()
                )
                if str(value) in {"applied", "rejected", "superseded"}
            }
            available_proposals: list[tuple[int, tuple[str, str, str]]] = []
            raw_proposals = proposal_payload.get("edits")
            if isinstance(raw_proposals, list):
                for proposal_index, proposal in enumerate(raw_proposals):
                    if not isinstance(proposal, Mapping):
                        continue
                    if proposal.get("applicable") is False:
                        continue
                    try:
                        proposal_path = safe_project_path(str(proposal.get("path") or "main.tex"))
                    except LatexProjectImportError:
                        continue
                    proposal_find = str(proposal.get("find") or "")
                    if not proposal_find:
                        continue
                    available_proposals.append(
                        (
                            proposal_index,
                            (
                                proposal_path,
                                proposal_find,
                                str(proposal.get("replace") or ""),
                            ),
                        )
                    )
            proposal_count = len(available_proposals)
            applicable_proposal_indices = [
                proposal_index for proposal_index, _signature in available_proposals
            ]
            requested_proposal_indices: list[int] = []
            for edit in body.edits:
                try:
                    requested_path = safe_project_path(edit.path)
                except LatexProjectImportError as exc:
                    raise HTTPException(409, "the requested edit is not in the proposal") from exc
                signature = (requested_path, edit.find, edit.replace)
                match = next(
                    (candidate for candidate in available_proposals if candidate[1] == signature),
                    None,
                )
                if match is None:
                    raise HTTPException(409, "the requested edit is not in the proposal")
                proposal_index = match[0]
                existing_decision = proposal_decisions.get(str(proposal_index))
                if existing_decision == "rejected":
                    raise HTTPException(409, "the requested edit was rejected")
                if existing_decision == "superseded":
                    raise HTTPException(
                        409, "the requested edit depends on an earlier rejected edit"
                    )
                requested_proposal_indices.append(proposal_index)
                available_proposals.remove(match)
            requested_prefix: set[int] = set()
            for proposal_index in requested_proposal_indices:
                unresolved_prior = next(
                    (
                        prior_index
                        for prior_index in applicable_proposal_indices
                        if prior_index < proposal_index
                        and prior_index not in requested_prefix
                        and (proposal_decisions.get(str(prior_index)) != "applied")
                    ),
                    None,
                )
                if unresolved_prior is not None:
                    prior_decision = proposal_decisions.get(str(unresolved_prior))
                    if prior_decision in {"rejected", "superseded"}:
                        raise HTTPException(
                            409,
                            "the requested edit depends on an earlier rejected edit",
                        )
                    raise HTTPException(409, "review the earlier proposed edits first")
                requested_prefix.add(proposal_index)
            if body.auto and len(body.edits) != proposal_count:
                raise HTTPException(409, "automatic apply requires the complete verified proposal")
            normalized_edits = [
                (safe_project_path(edit.path), edit.find, edit.replace) for edit in body.edits
            ]
            edit_fingerprint = _writer_edit_set_fingerprint(normalized_edits)
            prior_receipts = session.scalars(
                select(WriterContributionRow)
                .where(
                    WriterContributionRow.document_id == doc.id,
                    WriterContributionRow.kind == _WRITER_APPLY_RECEIPT_KIND,
                )
                .order_by(WriterContributionRow.id.desc())
            ).all()
            receipt_exists = any(
                (row.payload or {}).get("message_id") == body.message_id
                and str((row.payload or {}).get("edit_fingerprint") or "") == edit_fingerprint
                for row in prior_receipts
            )
            legacy_receipt_exists = _writer_events_contain_completed_edit_set(
                proposal_events, normalized_edits
            )
            if receipt_exists or legacy_receipt_exists:
                decisions_changed = False
                for proposal_index in requested_proposal_indices:
                    if proposal_decisions.get(str(proposal_index)) != "applied":
                        proposal_decisions[str(proposal_index)] = "applied"
                        decisions_changed = True
                if decisions_changed:
                    proposal_payload["edit_decisions"] = proposal_decisions
                    proposal_message.payload = proposal_payload
                current_file_rows = session.scalars(
                    select(WriterFileRow).where(WriterFileRow.document_id == doc.id)
                ).all()
                current = {
                    "main.tex": doc.content,
                    **{row.path: row.content for row in current_file_rows},
                }
                current_revisions = {
                    "main.tex": doc.revision,
                    **{row.path: row.revision for row in current_file_rows},
                }
                if legacy_receipt_exists and (not receipt_exists):
                    session.add(
                        WriterContributionRow(
                            org_id=ctx.org_id,
                            document_id=doc.id,
                            kind=_WRITER_APPLY_RECEIPT_KIND,
                            payload={
                                "message_id": body.message_id,
                                "edit_fingerprint": edit_fingerprint,
                                "applied": list(range(len(body.edits))),
                                "document_revision": doc.revision,
                                "recovered_from_event_log": True,
                                **(
                                    {
                                        "repository_access": "private",
                                        "verification_status": "passed",
                                    }
                                    if private_repository_proposal
                                    else {}
                                ),
                            },
                        )
                    )
                return {
                    "applied": list(range(len(body.edits))),
                    "skipped": [],
                    "files": [
                        {
                            "path": path,
                            "content": source,
                            "revision": current_revisions[path],
                        }
                        for path, source in current.items()
                    ],
                    "idempotent": True,
                }
            if (
                repository_expected_writer_revision is not None
                and doc.revision != repository_expected_writer_revision
            ):
                raise HTTPException(
                    409,
                    "the manuscript changed after this repository proposal was prepared",
                )
            if repository_compile_input_sha256 is not None:
                _files, _bibliography, _assets, current_compile_input_sha256 = (
                    _repository_writer_compile_snapshot(session, doc=doc, ctx=ctx)
                )
                if current_compile_input_sha256 != repository_compile_input_sha256:
                    raise HTTPException(
                        409,
                        "the manuscript compile inputs changed after this repository proposal was prepared",
                    )
            locked_file_rows = session.scalars(
                select(WriterFileRow)
                .where(WriterFileRow.document_id == doc.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).all()
            current = {
                "main.tex": doc.content,
                **{row.path: row.content for row in locked_file_rows},
            }
            candidate = dict(current)
            applied: list[int] = []
            skipped: list[dict[str, Any]] = []
            for index, edit in enumerate(body.edits):
                try:
                    path = safe_project_path(edit.path)
                except LatexProjectImportError:
                    skipped.append({"index": index, "reason": "unsafe path"})
                    continue
                source = candidate.get(path)
                occurrences = source.count(edit.find) if source is not None else 0
                if occurrences != 1:
                    skipped.append(
                        {
                            "index": index,
                            "reason": "anchor changed" if occurrences == 0 else "ambiguous anchor",
                            "occurrences": occurrences,
                        }
                    )
                    continue
                assert source is not None
                candidate[path] = source.replace(edit.find, edit.replace, 1)
                applied.append(index)
            if skipped:
                skipped.extend({"index": index, "reason": "batch not applied"} for index in applied)
                skipped.sort(key=lambda item: int(item["index"]))
                applied = []
                candidate = dict(current)
                failure_event: dict[str, Any] = {
                    "id": next_proposal_event_id,
                    "event": "tool.failed",
                    "tool": "manuscript.apply_change",
                    "label": "Verified patch was not applied",
                    "detail": "The current manuscript no longer matches every source anchor. No part of the patch was applied. Regenerate it against the current source.",
                    "output": {"applied": False, "skipped": skipped},
                    "created_at": datetime.now(UTC).isoformat(),
                }
                if proposal_turn_id:
                    failure_event["turn_id"] = proposal_turn_id
                proposal_events.append(failure_event)
                next_proposal_event_id += 1
                proposal_payload["agent_events"] = proposal_events
                proposal_message.payload = proposal_payload
            if applied:
                _create_project_snapshot(session, doc, "before AI edit", created_by=ctx.user_id)
                doc.content = candidate["main.tex"]
                doc.revision += 1
                doc.updated_by = ctx.user_id
                doc.compile_status = "none"
                doc.compile_log = ""
                file_rows = {row.path: row for row in locked_file_rows}
                for path, source in candidate.items():
                    if path == "main.tex":
                        continue
                    file_rows[path].content = source
                    file_rows[path].revision += 1
                    file_rows[path].updated_by = ctx.user_id
                for index in applied:
                    edit = body.edits[index]
                    session.add(
                        WriterContributionRow(
                            org_id=ctx.org_id,
                            document_id=doc.id,
                            kind="ai_edit_applied",
                            payload={
                                "path": edit.path,
                                "chars_added": len(edit.replace),
                                "chars_removed": len(edit.find),
                                "auto": body.auto,
                                "message_id": body.message_id,
                                **(
                                    {
                                        "repository_access": "private",
                                        "verification_status": "passed",
                                    }
                                    if private_repository_proposal
                                    else {}
                                ),
                            },
                        )
                    )
                session.add(
                    WriterContributionRow(
                        org_id=ctx.org_id,
                        document_id=doc.id,
                        kind=_WRITER_APPLY_RECEIPT_KIND,
                        payload={
                            "message_id": body.message_id,
                            "edit_fingerprint": edit_fingerprint,
                            "applied": applied,
                            "document_revision": doc.revision,
                            **(
                                {
                                    "repository_access": "private",
                                    "verification_status": "passed",
                                }
                                if private_repository_proposal
                                else {}
                            ),
                        },
                    )
                )
                for index in applied:
                    edit = body.edits[index]
                    path = safe_project_path(edit.path)
                    proposal_decisions[str(requested_proposal_indices[index])] = "applied"
                    already_recorded = any(
                        event.get("event") == "change.completed"
                        and event.get("tool") == "manuscript.apply_change"
                        and (str((event.get("input") or {}).get("path") or "") == path)
                        and (event.get("before") == edit.find)
                        and (event.get("after") == edit.replace)
                        for event in proposal_events
                    )
                    if already_recorded:
                        continue
                    completed_event: dict[str, Any] = {
                        "id": next_proposal_event_id,
                        "event": "change.completed",
                        "tool": "manuscript.apply_change",
                        "operation": "edit_source",
                        "label": f"Edit {path}",
                        "detail": "Applied the server-validated source change.",
                        "input": {
                            "operation": "edit_source",
                            "path": path,
                            "proposal_index": requested_proposal_indices[index],
                        },
                        "before": edit.find,
                        "after": edit.replace,
                        "output": {
                            "applied": True,
                            "auto": body.auto,
                            "path": path,
                            "proposal_index": requested_proposal_indices[index],
                        },
                        "applied": True,
                        "index": index + 1,
                        "total": len(body.edits),
                        "created_at": datetime.now(UTC).isoformat(),
                    }
                    if proposal_turn_id:
                        completed_event["turn_id"] = proposal_turn_id
                    proposal_events.append(completed_event)
                    next_proposal_event_id += 1
                proposal_payload["agent_events"] = proposal_events
                proposal_payload["edit_decisions"] = proposal_decisions
                proposal_message.payload = proposal_payload
            candidate_revisions = {
                "main.tex": doc.revision,
                **{row.path: row.revision for row in locked_file_rows},
            }
            return {
                "applied": applied,
                "skipped": skipped,
                "files": [
                    {
                        "path": path,
                        "content": source,
                        "revision": candidate_revisions[path],
                    }
                    for path, source in candidate.items()
                ],
                "idempotent": False,
            }

    @router.post("/writer/{doc_id}/edits/reject")
    def reject_writer_edit(
        doc_id: str, body: WriterEditReject, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Persist a human rejection without changing manuscript source."""
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            locked_doc = session.scalar(
                select(WriterDocumentRow)
                .where(WriterDocumentRow.id == doc.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            assert locked_doc is not None
            proposal_message = session.scalar(
                select(WriterMessageRow)
                .where(
                    WriterMessageRow.id == body.message_id,
                    WriterMessageRow.document_id == locked_doc.id,
                    WriterMessageRow.org_id == ctx.org_id,
                    WriterMessageRow.role == "assistant",
                )
                .with_for_update()
            )
            if proposal_message is None:
                raise HTTPException(409, "the assistant proposal is unavailable")
            proposal_payload = dict(proposal_message.payload or {})
            raw_proposals = proposal_payload.get("edits")
            if not isinstance(raw_proposals, list) or body.index >= len(raw_proposals):
                raise HTTPException(409, "the requested edit is not in the proposal")
            raw_edit = raw_proposals[body.index]
            if not isinstance(raw_edit, Mapping) or raw_edit.get("applicable") is False:
                raise HTTPException(409, "the requested edit is not reviewable")
            try:
                path = safe_project_path(str(raw_edit.get("path") or "main.tex"))
            except LatexProjectImportError as exc:
                raise HTTPException(409, "the requested edit is not reviewable") from exc
            find = str(raw_edit.get("find") or "")
            replace = str(raw_edit.get("replace") or "")
            if not find:
                raise HTTPException(409, "the requested edit is not reviewable")
            raw_proposal_decisions = proposal_payload.get("edit_decisions")
            proposal_decisions = {
                str(key): str(value)
                for key, value in (
                    raw_proposal_decisions.items()
                    if isinstance(raw_proposal_decisions, Mapping)
                    else ()
                )
                if str(value) in {"applied", "rejected", "superseded"}
            }
            decision_key = str(body.index)
            if proposal_decisions.get(decision_key) == "applied":
                raise HTTPException(409, "the requested edit was already applied")
            if proposal_decisions.get(decision_key) == "rejected":
                return {
                    "message_id": body.message_id,
                    "index": body.index,
                    "status": "rejected",
                    "idempotent": True,
                    "superseded": [
                        int(key)
                        for key, value in proposal_decisions.items()
                        if value == "superseded" and int(key) > body.index
                    ],
                }
            if proposal_decisions.get(decision_key) == "superseded":
                raise HTTPException(409, "the requested edit was already superseded")
            proposal_events = [
                dict(event)
                for event in proposal_payload.get("agent_events", [])
                if isinstance(event, Mapping)
            ]
            already_applied = any(
                event.get("event") == "change.completed"
                and event.get("tool") == "manuscript.apply_change"
                and (str((event.get("input") or {}).get("path") or "") == path)
                and (event.get("before") == find)
                and (event.get("after") == replace)
                and (event.get("applied") is not False)
                for event in proposal_events
            )
            if already_applied:
                raise HTTPException(409, "the requested edit was already applied")
            next_event_id = (
                max(
                    (
                        int(event.get("id") or 0)
                        for event in proposal_events
                        if str(event.get("id") or "").isdigit()
                    ),
                    default=0,
                )
                + 1
            )
            turn_id = next(
                (
                    str(event.get("turn_id") or "")
                    for event in reversed(proposal_events)
                    if str(event.get("turn_id") or "")
                ),
                "",
            )
            rejected_event: dict[str, Any] = {
                "id": next_event_id,
                "event": "change.rejected",
                "tool": "manuscript.review_change",
                "operation": "reject_edit",
                "label": f"Rejected edit in {path}",
                "detail": "Kept the current source unchanged.",
                "input": {
                    "operation": "reject_edit",
                    "path": path,
                    "proposal_index": body.index,
                },
                "before": find,
                "after": replace,
                "output": {
                    "rejected": True,
                    "path": path,
                    "proposal_index": body.index,
                },
                "applied": False,
                "index": body.index + 1,
                "total": len(raw_proposals),
                "created_at": datetime.now(UTC).isoformat(),
            }
            if turn_id:
                rejected_event["turn_id"] = turn_id
            proposal_events.append(rejected_event)
            proposal_decisions[decision_key] = "rejected"
            superseded: list[int] = []
            for proposal_index in range(body.index + 1, len(raw_proposals)):
                proposal = raw_proposals[proposal_index]
                if not isinstance(proposal, Mapping) or proposal.get("applicable") is False:
                    continue
                proposal_key = str(proposal_index)
                if proposal_decisions.get(proposal_key) in {
                    "applied",
                    "rejected",
                    "superseded",
                }:
                    continue
                proposal_decisions[proposal_key] = "superseded"
                superseded.append(proposal_index)
            proposal_payload["agent_events"] = proposal_events
            proposal_payload["edit_decisions"] = proposal_decisions
            proposal_message.payload = proposal_payload
            return {
                "message_id": body.message_id,
                "index": body.index,
                "status": "rejected",
                "idempotent": False,
                "superseded": superseded,
            }

    @router.get("/writer/{doc_id}/audit")
    def writer_audit(doc_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """Run a traceable project-wide claim, citation and consistency audit."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            works = _writer_works(session, ctx, list(doc.run_ids or []))
            sources = _writer_sources(session, doc.id)
            citations = [
                *_writer_citation_rows(works),
                *[{"key": row.cite_key, "title": row.title, "year": row.year} for row in sources],
            ]
            analyses: list[dict[str, Any]] = []
            if doc.project_id is not None:
                for row in session.scalars(
                    select(AnalysisRecipeRow).where(
                        AnalysisRecipeRow.project_id == doc.project_id,
                        AnalysisRecipeRow.org_id == ctx.org_id,
                    )
                ).all():
                    latest = session.scalar(
                        select(func.max(DatasetVersionRow.version)).where(
                            DatasetVersionRow.dataset_id == row.dataset_id
                        )
                    )
                    analyses.append(
                        {
                            "public_id": row.public_id,
                            "dataset_version": row.dataset_version,
                            "latest_dataset_version": int(latest or row.dataset_version),
                        }
                    )
            return audit_project(_writer_project_files(session, doc), citations, analyses)

    @router.post("/writer/{doc_id}/contributions", status_code=201)
    def log_writer_contributions(
        doc_id: str,
        body: WriterContributionEvents,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """The client reports which AI proposals actually landed (manual or
        auto apply). Append-only; feeds the contribution log."""
        allowed = {"ai_edit_applied"}
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            logged = 0
            for event in body.events:
                kind = str(event.get("kind", ""))
                if kind not in allowed:
                    continue
                try:
                    chars_added = max(0, int(event.get("chars_added") or 0))
                    chars_removed = max(0, int(event.get("chars_removed") or 0))
                except (TypeError, ValueError):
                    continue
                message_id = event.get("message_id")
                session.add(
                    WriterContributionRow(
                        org_id=ctx.org_id,
                        document_id=doc.id,
                        kind=kind,
                        payload={
                            "chars_added": chars_added,
                            "chars_removed": chars_removed,
                            "auto": bool(event.get("auto")),
                            "message_id": message_id if isinstance(message_id, int) else None,
                        },
                    )
                )
                logged += 1
        return {"logged": logged}

    @router.get("/writer/{doc_id}/contribution-log")
    def writer_contribution_log(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """The AI transparency report: counted from recorded events only
        (assistant turns, applied proposals, compiles, uploads), with an
        honest disclosure paragraph ready to paste or insert."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            messages = session.scalars(
                select(WriterMessageRow)
                .where(WriterMessageRow.document_id == doc.id)
                .order_by(WriterMessageRow.id)
            ).all()
            contributions = session.scalars(
                select(WriterContributionRow)
                .where(WriterContributionRow.document_id == doc.id)
                .order_by(WriterContributionRow.id)
            ).all()
            snapshots = session.scalars(
                select(WriterSnapshotRow.note).where(WriterSnapshotRow.document_id == doc.id)
            ).all()
            assets = session.scalars(
                select(WriterAssetRow).where(WriterAssetRow.document_id == doc.id)
            ).all()
            linked = session.scalars(
                select(Run).where(Run.id.in_(list(doc.run_ids or [])), Run.org_id == ctx.org_id)
            ).all()
            assistant_turns = [m for m in messages if m.role == "assistant"]
            applied_events = [c for c in contributions if c.kind == "ai_edit_applied"]
            summary = {
                "assistant_turns": len(assistant_turns),
                "edits_proposed": sum(
                    len((m.payload or {}).get("edits") or []) for m in assistant_turns
                ),
                "edits_applied": len(applied_events),
                "edits_applied_auto": sum(
                    1 for c in applied_events if (c.payload or {}).get("auto")
                ),
                "ai_chars_added": sum(
                    int((c.payload or {}).get("chars_added") or 0) for c in applied_events
                ),
                "ai_chars_removed": sum(
                    int((c.payload or {}).get("chars_removed") or 0) for c in applied_events
                ),
                "compiles": sum(1 for note in snapshots if note == "compile"),
                "snapshots": len(snapshots),
                "figures": len(assets),
                "readable_pdfs": sum(1 for a in assets if a.text_content),
                "linked_searches": [r.public_id for r in linked],
                "created_at": doc.created_at.isoformat(),
                "updated_at": doc.updated_at.isoformat(),
            }
            events = [
                {
                    "kind": c.kind,
                    "payload": {
                        "repository_access": "private",
                        "verification_status": str(
                            (c.payload or {}).get("verification_status") or "passed"
                        ),
                    }
                    if (c.payload or {}).get("repository_access") == "private"
                    else c.payload,
                    "created_at": c.created_at.isoformat(),
                }
                for c in contributions[-100:]
            ]
        return {
            "summary": summary,
            "events": events,
            "disclosure": build_disclosure(summary),
            "disclosure_tex": disclosure_tex(summary),
        }

    return router

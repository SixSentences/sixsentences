"""Writing service: documents routes (20 operations under /writer)."""

import base64
import binascii
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.pdf import PdfTextExtractor
from sixsentences_server.acquisition.upload import UploadError, validate_pdf_structure
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.entitlements import _require_capability, _require_storage
from sixsentences_server.api.shared.projects import _owned_project, _project_event
from sixsentences_server.api.shared.runs import _owned_run
from sixsentences_server.api.shared.writer import (
    _owned_writer_doc,
    _writer_assets_dir,
    _writer_project_files,
    _writer_role,
)
from sixsentences_server.api.writing.helpers import (
    _create_project_snapshot,
    _load_template_project,
    _snapshot_files,
    _writer_conflict,
    _writer_json,
    _writer_pdf_path,
    _writer_sources_dir,
    _writer_synctex_path,
)
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    EvidenceClaimRow,
    ResearchDatasetRow,
    SubmissionRow,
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
    db_session,
)
from sixsentences_server.core.db import companion_paper_run_owner as _companion_paper_run_owner
from sixsentences_server.core.plans import Capability
from sixsentences_server.core.uploads import UnsafeImageError, decode_image
from sixsentences_server.writer.collaboration import merge_text
from sixsentences_server.writer.docx_import import DocxImportError, docx_to_latex
from sixsentences_server.writer.intelligence import snapshot_diff
from sixsentences_server.writer.project_import import (
    LatexProjectImportError,
    import_latex_project,
    safe_project_path,
)
from sixsentences_server.writer.service import (
    TEMPLATES,
    SynctexUnavailableError,
    synctex_forward,
    synctex_inverse,
)


class WriterCreate(BaseModel):
    title: str = Field(default="Untitled", max_length=200)
    objective: str = Field(default="", max_length=2000)
    template: str = Field(
        default="article",
        pattern="^(article|review|thesis|ieee|report|proposal|beamer|poster|abstract|blank)$",
    )
    template_id: int | None = None
    run_ids: list[int] = Field(default=[], max_length=10)
    project_id: int | None = None


class WriterImportRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    content_base64: str = Field(min_length=1, max_length=14000000)
    project_id: int | None = None


class WriterFileCreate(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    content: str = Field(default="", max_length=2000000)


class WriterFilePatch(BaseModel):
    path: str | None = Field(default=None, min_length=1, max_length=300)
    content: str | None = Field(default=None, max_length=2000000)
    expected_revision: int | None = Field(default=None, ge=1)
    base_content: str | None = Field(default=None, max_length=2000000)


class WriterPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    content: str | None = Field(default=None, max_length=2000000)
    run_ids: list[int] | None = Field(default=None, max_length=10)
    dataset_ids: list[str] | None = Field(default=None, max_length=20)
    project_id: int | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    base_content: str | None = Field(default=None, max_length=2000000)


class WriterSnapshotCreate(BaseModel):
    note: str = Field(default="", max_length=120)


class WriterAssetCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    content_base64: str = Field(min_length=1, max_length=14000000)


def _merge_revisioned_content(
    *,
    path: str,
    current: str,
    current_revision: int,
    current_updated_by: int | None,
    incoming: str,
    expected_revision: int | None,
    base_content: str | None,
) -> tuple[str, bool]:
    if expected_revision is None or expected_revision == current_revision:
        return (incoming, False)
    if base_content is None:
        raise _writer_conflict(
            path=path,
            revision=current_revision,
            content=current,
            updated_by=current_updated_by,
        )
    merged = merge_text(base_content, incoming, current)
    if merged is None:
        raise _writer_conflict(
            path=path,
            revision=current_revision,
            content=current,
            updated_by=current_updated_by,
        )
    return (merged, True)


def _validated_run_ids(session: Session, ctx: AuthContext, run_ids: list[int]) -> list[int]:
    cleaned: list[int] = []
    for run_id in dict.fromkeys(run_ids):
        run = _owned_run(session, run_id, ctx)
        if _companion_paper_run_owner(run) is not None:
            raise HTTPException(
                409,
                "Private Companion paper chats cannot be linked to shared manuscripts",
            )
        cleaned.append(run.id)
    return cleaned


def _validated_dataset_ids(session: Session, ctx: AuthContext, dataset_ids: list[str]) -> list[str]:
    cleaned: list[str] = []
    for public_id in dict.fromkeys(dataset_ids):
        row = session.scalar(
            select(ResearchDatasetRow).where(
                ResearchDatasetRow.public_id == public_id,
                ResearchDatasetRow.org_id == ctx.org_id,
            )
        )
        if row is None:
            raise HTTPException(404, f"dataset {public_id} not found")
        cleaned.append(row.public_id)
    return cleaned


_ASSET_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def build_router(ctx: AppContext) -> APIRouter:
    """Register the documents routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/writer", status_code=201)
    def create_writer_document(
        body: WriterCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """A new LaTeX document from a template, wired to the given runs so
        the bibliography stays live with their include sets."""
        template_files: list[tuple[str, str]] = []
        template_assets: list[tuple[str, bytes]] = []
        with db_session() as session:
            run_ids = _validated_run_ids(session, ctx, body.run_ids)
            if body.project_id is not None:
                project = _owned_project(session, body.project_id, ctx, lock=True)
            content = TEMPLATES[body.template]
            if body.template_id is not None:
                custom = session.get(WriterTemplateRow, body.template_id)
                if custom is None or custom.org_id != ctx.org_id:
                    raise HTTPException(404, "template not found")
                content = custom.content
                origin = session.scalar(
                    select(WriterTemplateOriginRow).where(
                        WriterTemplateOriginRow.template_id == custom.id
                    )
                )
                if origin is not None:
                    package_main, template_files, template_assets = _load_template_project(origin)
                    content = package_main
                    _require_storage(
                        session,
                        ctx,
                        sum((len(asset) for _path, asset in template_assets)),
                    )
            doc = WriterDocumentRow(
                org_id=ctx.org_id,
                created_by=ctx.user_id,
                updated_by=ctx.user_id,
                project_id=body.project_id,
                title=body.title.strip() or "Untitled",
                content=content,
                run_ids=run_ids,
                dataset_ids=[],
            )
            session.add(doc)
            session.flush()
            if body.objective.strip():
                session.add(
                    WriterMessageRow(
                        org_id=ctx.org_id,
                        document_id=doc.id,
                        role="user",
                        content=f"Writing objective: {body.objective.strip()}",
                        payload={"kind": "workspace_handoff"},
                    )
                )
            for path, source in template_files:
                session.add(
                    WriterFileRow(
                        org_id=ctx.org_id,
                        document_id=doc.id,
                        path=path,
                        content=source,
                        updated_by=ctx.user_id,
                    )
                )
            for filename, asset in template_assets:
                session.add(
                    WriterAssetRow(
                        org_id=ctx.org_id,
                        document_id=doc.id,
                        filename=filename,
                        byte_size=len(asset),
                    )
                )
            if body.project_id is not None:
                _project_event(session, project, ctx, "manuscript_added", {"document_id": doc.id})
            payload = _writer_json(doc, full=True, access_role="owner")
            resolved_id = doc.id
        for filename, asset in template_assets:
            target = _writer_assets_dir(resolved_id) / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(asset)
        return payload

    @router.get("/writer")
    def list_writer_documents(
        limit: int = 200, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            docs = session.scalars(
                select(WriterDocumentRow)
                .where(WriterDocumentRow.org_id == ctx.org_id)
                .order_by(WriterDocumentRow.updated_at.desc())
                .limit(max(1, min(limit, 500)))
            ).all()
            visible: list[dict[str, Any]] = []
            for doc in docs:
                access_role = _writer_role(session, doc, ctx)
                if access_role is None:
                    continue
                visible.append(_writer_json(doc, full=False, access_role=access_role))
            return visible

    @router.post("/writer/import", status_code=201)
    def import_writer_project(
        body: WriterImportRequest, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Import Word, one LaTeX file, or a complete zipped LaTeX project."""
        with db_session() as session:
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
        safe = Path(body.filename).name
        try:
            blob = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "invalid base64 payload") from exc
        if len(blob) > 25000000:
            raise HTTPException(422, "imports are limited to 25 MB")
        files: list[tuple[str, str]] = []
        if safe.lower().endswith(".docx"):
            title = safe[: -len(".docx")].replace("-", " ").replace("_", " ").strip()
            try:
                latex, images = docx_to_latex(blob, title or "Imported document")
            except DocxImportError as exc:
                raise HTTPException(422, str(exc)) from exc
        else:
            try:
                title, latex, files, images = import_latex_project(blob, safe)
            except LatexProjectImportError as exc:
                raise HTTPException(422, str(exc)) from exc
        with db_session() as session:
            _require_storage(session, ctx, sum((len(image) for _name, image in images)))
            if body.project_id is not None:
                project = _owned_project(session, body.project_id, ctx)
            doc = WriterDocumentRow(
                org_id=ctx.org_id,
                created_by=ctx.user_id,
                updated_by=ctx.user_id,
                project_id=body.project_id,
                title=title or "Imported document",
                content=latex,
                run_ids=[],
                dataset_ids=[],
            )
            session.add(doc)
            session.flush()
            for path, source in files:
                session.add(
                    WriterFileRow(org_id=ctx.org_id, document_id=doc.id, path=path, content=source)
                )
            for filename, image in images:
                session.add(
                    WriterAssetRow(
                        org_id=ctx.org_id,
                        document_id=doc.id,
                        filename=filename,
                        byte_size=len(image),
                    )
                )
            payload = _writer_json(doc, full=True, access_role="owner")
            if body.project_id is not None:
                _project_event(session, project, ctx, "manuscript_added", {"document_id": doc.id})
            resolved_id = doc.id
        for filename, image in images:
            target = _writer_assets_dir(resolved_id) / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(image)
        return payload

    @router.get("/writer/{doc_id}")
    def get_writer_document(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            access_role = _writer_role(session, doc, ctx)
            assert access_role is not None
            return _writer_json(doc, full=True, access_role=access_role)

    @router.patch("/writer/{doc_id}")
    def patch_writer_document(
        doc_id: str, body: WriterPatch, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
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
            merged = False
            if body.title is not None:
                doc.title = body.title.strip() or "Untitled"
            if body.content is not None:
                doc.content, merged = _merge_revisioned_content(
                    path="main.tex",
                    current=doc.content,
                    current_revision=doc.revision,
                    current_updated_by=doc.updated_by,
                    incoming=body.content,
                    expected_revision=body.expected_revision,
                    base_content=body.base_content,
                )
                doc.revision += 1
                doc.updated_by = ctx.user_id
                doc.compile_status = "none"
                doc.compile_log = ""
            if body.run_ids is not None:
                doc.run_ids = _validated_run_ids(session, ctx, body.run_ids)
            if body.dataset_ids is not None:
                doc.dataset_ids = _validated_dataset_ids(session, ctx, body.dataset_ids)
            if "project_id" in body.model_fields_set:
                if body.project_id is not None:
                    project = _owned_project(session, body.project_id, ctx)
                    _project_event(
                        session,
                        project,
                        ctx,
                        "manuscript_added",
                        {"document_id": doc.id},
                    )
                doc.project_id = body.project_id
            session.flush()
            access_role = _writer_role(session, doc, ctx)
            assert access_role is not None
            payload = _writer_json(doc, full=body.content is not None, access_role=access_role)
            payload["merged"] = merged
            return payload

    @router.delete("/writer/{doc_id}")
    def delete_writer_document(
        doc_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="owner")
            resolved_id = doc.id
            session.execute(
                delete(WriterSnapshotRow).where(WriterSnapshotRow.document_id == doc.id)
            )
            session.execute(delete(WriterMessageRow).where(WriterMessageRow.document_id == doc.id))
            session.execute(delete(WriterAssetRow).where(WriterAssetRow.document_id == doc.id))
            session.execute(
                delete(WriterContributionRow).where(WriterContributionRow.document_id == doc.id)
            )
            session.execute(delete(WriterSourceRow).where(WriterSourceRow.document_id == doc.id))
            session.execute(
                delete(WriterInterviewContextRow).where(
                    WriterInterviewContextRow.document_id == doc.id
                )
            )
            session.execute(
                delete(WriterSurveyContextRow).where(WriterSurveyContextRow.document_id == doc.id)
            )
            session.execute(delete(WriterFileRow).where(WriterFileRow.document_id == doc.id))
            session.execute(delete(WriterCommentRow).where(WriterCommentRow.document_id == doc.id))
            session.execute(delete(WriterShareRow).where(WriterShareRow.document_id == doc.id))
            session.execute(
                delete(WriterPresenceRow).where(WriterPresenceRow.document_id == doc.id)
            )
            session.execute(
                delete(WriterCollaboratorRow).where(WriterCollaboratorRow.document_id == doc.id)
            )
            session.execute(
                update(EvidenceClaimRow)
                .where(EvidenceClaimRow.writer_document_id == doc.id)
                .values(writer_document_id=None)
            )
            session.execute(
                update(SubmissionRow)
                .where(SubmissionRow.writer_document_id == doc.id)
                .values(writer_document_id=None)
            )
            session.execute(
                update(WriterDocumentRow)
                .where(WriterDocumentRow.derived_from_document_id == doc.id)
                .values(derived_from_document_id=None)
            )
            session.delete(doc)
        _writer_pdf_path(resolved_id).unlink(missing_ok=True)
        shutil.rmtree(_writer_assets_dir(resolved_id), ignore_errors=True)
        shutil.rmtree(_writer_sources_dir(resolved_id), ignore_errors=True)
        return {"ok": True}

    @router.get("/writer/{doc_id}/files")
    def writer_files(doc_id: str, ctx: AuthContext = Depends(require_auth)) -> list[dict[str, Any]]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            rows = session.scalars(
                select(WriterFileRow)
                .where(WriterFileRow.document_id == doc.id)
                .order_by(WriterFileRow.path)
            ).all()
            return [
                {
                    "id": 0,
                    "path": "main.tex",
                    "content": doc.content,
                    "main": True,
                    "revision": doc.revision,
                    "updated_by": doc.updated_by,
                },
                *[
                    {
                        "id": row.id,
                        "path": row.path,
                        "content": row.content,
                        "main": False,
                        "revision": row.revision,
                        "updated_by": row.updated_by,
                    }
                    for row in rows
                ],
            ]

    @router.post("/writer/{doc_id}/files", status_code=201)
    def create_writer_file(
        doc_id: str, body: WriterFileCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        try:
            path = safe_project_path(body.path)
        except LatexProjectImportError as exc:
            raise HTTPException(422, str(exc)) from exc
        if path == "main.tex":
            raise HTTPException(409, "main.tex already exists")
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
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
            existing = session.scalar(
                select(WriterFileRow).where(
                    WriterFileRow.document_id == doc.id, WriterFileRow.path == path
                )
            )
            if existing is not None:
                raise HTTPException(409, "a file with that path already exists")
            row = WriterFileRow(
                org_id=ctx.org_id,
                document_id=doc.id,
                path=path,
                content=body.content,
                updated_by=ctx.user_id,
            )
            session.add(row)
            doc.compile_status = "none"
            doc.compile_log = ""
            session.flush()
            return {
                "id": row.id,
                "path": row.path,
                "content": row.content,
                "main": False,
                "revision": row.revision,
                "updated_by": row.updated_by,
            }

    @router.patch("/writer/{doc_id}/files/{file_id}")
    def patch_writer_file(
        doc_id: str,
        file_id: int,
        body: WriterFilePatch,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        if body.path is None and body.content is None:
            raise HTTPException(422, "provide a path or file content")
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
            row = session.scalar(
                select(WriterFileRow)
                .where(WriterFileRow.id == file_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is None or row.document_id != doc.id:
                raise HTTPException(404, "file not found")
            if body.path is not None:
                try:
                    next_path = safe_project_path(body.path)
                except LatexProjectImportError as exc:
                    raise HTTPException(422, str(exc)) from exc
                if next_path == "main.tex":
                    raise HTTPException(409, "main.tex is the fixed project entry point")
                collision = session.scalar(
                    select(WriterFileRow).where(
                        WriterFileRow.document_id == doc.id,
                        WriterFileRow.path == next_path,
                        WriterFileRow.id != row.id,
                    )
                )
                if collision is not None:
                    raise HTTPException(409, "a file with that path already exists")
                row.path = next_path
            merged = False
            if body.content is not None:
                row.content, merged = _merge_revisioned_content(
                    path=row.path,
                    current=row.content,
                    current_revision=row.revision,
                    current_updated_by=row.updated_by,
                    incoming=body.content,
                    expected_revision=body.expected_revision,
                    base_content=body.base_content,
                )
            row.revision += 1
            row.updated_by = ctx.user_id
            doc.compile_status = "none"
            doc.compile_log = ""
            return {
                "id": row.id,
                "path": row.path,
                "content": row.content,
                "main": False,
                "revision": row.revision,
                "updated_by": row.updated_by,
                "merged": merged,
            }

    @router.delete("/writer/{doc_id}/files/{file_id}")
    def delete_writer_file(
        doc_id: str, file_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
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
            row = session.scalar(
                select(WriterFileRow)
                .where(WriterFileRow.id == file_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is None or row.document_id != doc.id:
                raise HTTPException(404, "file not found")
            session.delete(row)
            doc.compile_status = "none"
            doc.compile_log = ""
        return {"ok": True}

    @router.get("/writer/{doc_id}/snapshots")
    def writer_snapshots(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            rows = session.scalars(
                select(WriterSnapshotRow)
                .where(WriterSnapshotRow.document_id == doc.id)
                .order_by(WriterSnapshotRow.id.desc())
            ).all()
            return [
                {
                    "id": row.id,
                    "note": row.note,
                    "chars": len(row.content),
                    "files": len(_snapshot_files(row)),
                    "summary": row.semantic_summary or "Legacy main.tex snapshot",
                    "changes": list(row.changes or []),
                    "created_at": row.created_at.isoformat(),
                }
                for row in rows
            ]

    @router.post("/writer/{doc_id}/snapshots", status_code=201)
    def create_writer_snapshot(
        doc_id: str,
        body: WriterSnapshotCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            snapshot = _create_project_snapshot(
                session, doc, body.note.strip() or "manual", created_by=ctx.user_id
            )
            session.flush()
            return {
                "id": snapshot.id,
                "note": snapshot.note,
                "summary": snapshot.semantic_summary,
            }

    @router.get("/writer/{doc_id}/snapshots/{snapshot_id}/diff")
    def writer_snapshot_diff(
        doc_id: str, snapshot_id: int, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            snapshot = session.get(WriterSnapshotRow, snapshot_id)
            if snapshot is None or snapshot.document_id != doc.id:
                raise HTTPException(404, "snapshot not found")
            previous = session.scalar(
                select(WriterSnapshotRow)
                .where(
                    WriterSnapshotRow.document_id == doc.id,
                    WriterSnapshotRow.id < snapshot.id,
                )
                .order_by(WriterSnapshotRow.id.desc())
            )
            before = _snapshot_files(previous) if previous is not None else {}
            return {
                "id": snapshot.id,
                "summary": snapshot.semantic_summary,
                "files": snapshot_diff(_snapshot_files(snapshot), before),
            }

    @router.post("/writer/{doc_id}/restore/{snapshot_id}")
    def restore_writer_snapshot(
        doc_id: str, snapshot_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Roll the document back to a snapshot (the current state is
        snapshotted first, so a restore is itself reversible)."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            snapshot = session.get(WriterSnapshotRow, snapshot_id)
            if snapshot is None or snapshot.document_id != doc.id:
                raise HTTPException(404, "snapshot not found")
            _create_project_snapshot(session, doc, "before restore", created_by=ctx.user_id)
            files = _snapshot_files(snapshot)
            doc.content = files.pop("main.tex", snapshot.content)
            doc.revision += 1
            doc.updated_by = ctx.user_id
            doc.compile_status = "none"
            doc.compile_log = ""
            existing = {
                row.path: row
                for row in session.scalars(
                    select(WriterFileRow).where(WriterFileRow.document_id == doc.id)
                ).all()
            }
            for path, source in files.items():
                if path in existing:
                    existing[path].content = source
                    existing[path].revision += 1
                    existing[path].updated_by = ctx.user_id
                else:
                    session.add(
                        WriterFileRow(
                            org_id=doc.org_id,
                            document_id=doc.id,
                            path=path,
                            content=source,
                            updated_by=ctx.user_id,
                        )
                    )
            for path, row in existing.items():
                if path not in files:
                    session.delete(row)
            return _writer_json(doc, full=True)

    @router.get("/writer/{doc_id}/sync/source")
    def writer_sync_source(
        doc_id: str,
        path: str,
        line: int,
        column: int = 1,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            resolved_id = doc.id
            try:
                safe_path = safe_project_path(path)
            except LatexProjectImportError as exc:
                raise HTTPException(422, str(exc)) from exc
            # Resolve to the *stored* project file name and use that from here
            # on. The request never names a path on disk: it selects one of this
            # document's own files, so a traversal or absolute path cannot be
            # rebuilt downstream from a string that only had to compare equal.
            stored_path = next(
                (name for name in _writer_project_files(session, doc) if name == safe_path),
                None,
            )
            if stored_path is None:
                raise HTTPException(404, "Writer file not found")
        pdf_path = _writer_pdf_path(resolved_id)
        sync_path = _writer_synctex_path(resolved_id)
        if not pdf_path.exists() or not sync_path.exists():
            raise HTTPException(409, "compile the manuscript to enable source sync")
        try:
            result = synctex_forward(
                pdf=pdf_path.read_bytes(),
                synctex=sync_path.read_bytes(),
                path=stored_path,
                line=line,
                column=column,
            )
        except SynctexUnavailableError as exc:
            raise HTTPException(503, "source sync is temporarily unavailable") from exc
        if result is None:
            raise HTTPException(404, "no rendered position for this source line")
        return result

    @router.get("/writer/{doc_id}/sync/pdf")
    def writer_sync_pdf(
        doc_id: str,
        page: int,
        x: float,
        y: float,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        with db_session() as session:
            resolved_id = _owned_writer_doc(session, doc_id, ctx).id
        pdf_path = _writer_pdf_path(resolved_id)
        sync_path = _writer_synctex_path(resolved_id)
        if not pdf_path.exists() or not sync_path.exists():
            raise HTTPException(409, "compile the manuscript to enable PDF sync")
        try:
            result = synctex_inverse(
                pdf=pdf_path.read_bytes(),
                synctex=sync_path.read_bytes(),
                page=page,
                x=x,
                y=y,
            )
        except SynctexUnavailableError as exc:
            raise HTTPException(503, "PDF sync is temporarily unavailable") from exc
        if result is None:
            raise HTTPException(404, "no source position for this PDF coordinate")
        return result

    @router.get("/writer/{doc_id}/assets")
    def writer_assets(
        doc_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            rows = session.scalars(
                select(WriterAssetRow)
                .where(WriterAssetRow.document_id == doc.id)
                .order_by(WriterAssetRow.id)
            ).all()
            return [
                {
                    "id": row.id,
                    "filename": row.filename,
                    "byte_size": row.byte_size,
                    "readable": bool(row.text_content),
                    "created_at": row.created_at.isoformat(),
                }
                for row in rows
            ]

    @router.get("/writer/{doc_id}/assets/{asset_id}/image")
    def writer_asset_image(
        doc_id: str, asset_id: int, ctx: AuthContext = Depends(require_auth)
    ) -> Response:
        """The asset's pixels, so the Visuals menu can show what each file is."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            row = session.get(WriterAssetRow, asset_id)
            if row is None or row.document_id != doc.id:
                raise HTTPException(404, "asset not found")
            media_type = _ASSET_IMAGE_TYPES.get(Path(row.filename).suffix.lower())
            if media_type is None:
                raise HTTPException(404, "not an image asset")
            path = _writer_assets_dir(doc.id) / row.filename
            if not path.exists():
                raise HTTPException(404, "asset file is gone")
            blob = path.read_bytes()
        return Response(content=blob, media_type=media_type)

    @router.post("/writer/{doc_id}/assets", status_code=201)
    def upload_writer_asset(
        doc_id: str,
        body: WriterAssetCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Upload a figure or PDF. Files join every compile's working
        directory (so \\includegraphics{filename} just works), and PDFs
        additionally get their text extracted so the editing chat can read
        them as background material."""
        safe = Path(body.filename).name.replace(" ", "-")
        if not safe or not safe.lower().endswith((".png", ".jpg", ".jpeg", ".pdf")):
            raise HTTPException(422, "figures must be .png, .jpg or .pdf")
        try:
            blob = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "invalid base64 payload") from exc
        if len(blob) > 10000000:
            raise HTTPException(422, "figures are limited to 10 MB")
        text_content: str | None = None
        if safe.lower().endswith(".pdf"):
            try:
                validate_pdf_structure(blob)
            except UploadError as exc:
                raise HTTPException(422, str(exc)) from exc
            extracted = PdfTextExtractor().extract(blob, "application/pdf")
            text_content = extracted.text[:20000] or None
        else:
            try:
                decoded, image_format = decode_image(blob)
                decoded.close()
            except UnsafeImageError as exc:
                raise HTTPException(422, str(exc)) from exc
            expected_formats = {".png": {"PNG"}, ".jpg": {"JPEG"}, ".jpeg": {"JPEG"}}
            if image_format not in expected_formats[Path(safe).suffix.lower()]:
                raise HTTPException(422, "the image bytes do not match the filename extension")
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            resolved_id = doc.id
            existing = session.scalar(
                select(WriterAssetRow).where(
                    WriterAssetRow.document_id == doc.id,
                    WriterAssetRow.filename == safe,
                )
            )
            _require_storage(
                session,
                ctx,
                len(blob) - (existing.byte_size if existing is not None else 0),
            )
            if existing is None:
                existing = WriterAssetRow(org_id=ctx.org_id, document_id=doc.id, filename=safe)
                session.add(existing)
            existing.byte_size = len(blob)
            existing.text_content = text_content
            session.flush()
            asset_id = existing.id
        (_writer_assets_dir(resolved_id) / safe).write_bytes(blob)
        return {
            "id": asset_id,
            "filename": safe,
            "byte_size": len(blob),
            "readable": bool(text_content),
        }

    @router.delete("/writer/{doc_id}/assets/{asset_id}")
    def delete_writer_asset(
        doc_id: str, asset_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            resolved_id = doc.id
            row = session.get(WriterAssetRow, asset_id)
            if row is None or row.document_id != doc.id:
                raise HTTPException(404, "asset not found")
            filename = row.filename
            session.delete(row)
        (_writer_assets_dir(resolved_id) / filename).unlink(missing_ok=True)
        return {"ok": True}

    return router

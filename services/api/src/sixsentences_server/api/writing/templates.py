"""Writing service: templates routes (9 operations under /writer)."""

import hashlib
import shutil
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.entitlements import _require_capability, _require_storage
from sixsentences_server.api.writing.helpers import (
    _writer_template_dir,
    _writer_template_package_path,
)
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    WriterTemplateOriginRow,
    WriterTemplateRow,
    WriterTemplateShareRow,
    db_session,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.writer.template_import import TemplateImportError, inspect_remote_template


class WriterTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=300000)


class WriterTemplateLinkRequest(BaseModel):
    url: str = Field(min_length=12, max_length=2000)


class WriterTemplateLinkImport(WriterTemplateLinkRequest):
    rights_confirmed: bool = False


def _template_origin_json(
    origin: WriterTemplateOriginRow | None,
) -> dict[str, Any] | None:
    if origin is None:
        return None
    return {
        "provider": origin.provider,
        "source_url": origin.source_url,
        "upstream_url": origin.upstream_url,
        "author": origin.author,
        "license_name": origin.license_name,
        "license_url": origin.license_url,
        "license_status": origin.license_status,
        "rights_confirmed": origin.rights_confirmed,
        "package_bytes": origin.byte_size,
        "file_count": origin.file_count,
        "sha256": origin.package_sha256,
        "imported_at": origin.imported_at.isoformat(),
    }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the templates routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/writer/templates")
    def list_writer_templates(
        limit: int = 200, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            rows = session.scalars(
                select(WriterTemplateRow)
                .where(WriterTemplateRow.org_id == ctx.org_id)
                .order_by(WriterTemplateRow.updated_at.desc())
                .limit(max(1, min(limit, 500)))
            ).all()
            origins = {
                origin.template_id: origin
                for origin in session.scalars(
                    select(WriterTemplateOriginRow).where(
                        WriterTemplateOriginRow.org_id == ctx.org_id
                    )
                ).all()
            }
            return [
                {
                    "id": row.id,
                    "name": row.name,
                    "chars": len(row.content),
                    "updated_at": row.updated_at.isoformat(),
                    "origin": _template_origin_json(origins.get(row.id)),
                }
                for row in rows
            ]

    @router.post("/writer/templates/link/preview")
    def preview_writer_template_link(
        body: WriterTemplateLinkRequest, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Inspect a public template without persisting it."""
        with db_session() as session:
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
        try:
            package = inspect_remote_template(body.url)
        except TemplateImportError as exc:
            raise HTTPException(422, str(exc)) from exc
        return package.preview()

    @router.post("/writer/templates/link", status_code=201)
    def import_writer_template_link(
        body: WriterTemplateLinkImport, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Save a licensed public project as a reusable workspace template."""
        with db_session() as session:
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
        try:
            package = inspect_remote_template(body.url)
        except TemplateImportError as exc:
            raise HTTPException(422, str(exc)) from exc
        if package.rights_confirmation_required and (not body.rights_confirmed):
            raise HTTPException(
                422,
                "the source does not state a reusable license; confirm that you own the template or have permission to import it",
            )
        with db_session() as session:
            _require_storage(session, ctx, len(package.package))
            duplicate = session.scalar(
                select(WriterTemplateOriginRow).where(
                    WriterTemplateOriginRow.org_id == ctx.org_id,
                    WriterTemplateOriginRow.package_sha256 == package.sha256,
                )
            )
            if duplicate is not None:
                existing = session.get(WriterTemplateRow, duplicate.template_id)
                existing_name = existing.name if existing else "a template"
                raise HTTPException(409, f'this project is already saved as "{existing_name}"')
            row = WriterTemplateRow(
                org_id=ctx.org_id,
                name=package.title[:120] or "Imported template",
                content=package.main_content,
            )
            session.add(row)
            session.flush()
            origin = WriterTemplateOriginRow(
                org_id=ctx.org_id,
                template_id=row.id,
                provider=package.provider,
                source_url=package.source_url,
                upstream_url=package.upstream_url,
                author=package.author,
                license_name=package.license_name,
                license_url=package.license_url,
                license_status=package.license_status
                if package.license_status == "open"
                else "confirmed",
                rights_confirmed=bool(body.rights_confirmed),
                package_filename=package.package_filename,
                package_sha256=package.sha256,
                byte_size=len(package.package),
                file_count=package.file_count,
            )
            session.add(origin)
            package_path = _writer_template_package_path(
                row.id, package.package_filename, create=True
            )
            try:
                package_path.write_bytes(package.package)
            except OSError as exc:
                raise HTTPException(503, "the template package could not be stored") from exc
            session.flush()
            return {
                "id": row.id,
                "name": row.name,
                "chars": len(row.content),
                "updated_at": row.updated_at.isoformat(),
                "origin": _template_origin_json(origin),
            }

    @router.post("/writer/templates", status_code=201)
    def create_writer_template(
        body: WriterTemplateCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Save LaTeX as an org template: pasted, uploaded as .tex, or the
        current document via the editor's Save-as-template."""
        with db_session() as session:
            row = WriterTemplateRow(
                org_id=ctx.org_id,
                name=body.name.strip() or "Untitled template",
                content=body.content,
            )
            session.add(row)
            session.flush()
            return {"id": row.id, "name": row.name, "chars": len(row.content)}

    @router.get("/writer/templates/shared/{token}")
    def preview_shared_writer_template(token: str) -> dict[str, Any]:
        """Preview a bearer-linked template without exposing its LaTeX source."""
        with db_session() as session:
            share = session.scalar(
                select(WriterTemplateShareRow).where(WriterTemplateShareRow.token == token)
            )
            if share is None:
                raise HTTPException(404, "shared template not found")
            template = session.get(WriterTemplateRow, share.template_id)
            if template is None:
                raise HTTPException(404, "shared template not found")
            origin = session.scalar(
                select(WriterTemplateOriginRow).where(
                    WriterTemplateOriginRow.template_id == template.id
                )
            )
            return {
                "token": share.token,
                "name": template.name,
                "chars": len(template.content),
                "origin": _template_origin_json(origin),
                "created_at": share.created_at.isoformat(),
            }

    @router.post("/writer/templates/shared/{token}/import", status_code=201)
    def import_shared_writer_template(
        token: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Copy a shared template and its verified project package into this workspace."""
        package: bytes | None = None
        package_filename = ""
        with db_session() as session:
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
            share = session.scalar(
                select(WriterTemplateShareRow).where(WriterTemplateShareRow.token == token)
            )
            if share is None:
                raise HTTPException(404, "shared template not found")
            source = session.get(WriterTemplateRow, share.template_id)
            if source is None:
                raise HTTPException(404, "shared template not found")
            source_origin = session.scalar(
                select(WriterTemplateOriginRow).where(
                    WriterTemplateOriginRow.template_id == source.id
                )
            )
            if source_origin is not None:
                source_path = _writer_template_package_path(
                    source.id, source_origin.package_filename
                )
                try:
                    package = source_path.read_bytes()
                except OSError as exc:
                    raise HTTPException(409, "the shared template package is unavailable") from exc
                if hashlib.sha256(package).hexdigest() != source_origin.package_sha256:
                    raise HTTPException(
                        409, "the shared template package failed its integrity check"
                    )
                _require_storage(session, ctx, len(package))
                package_filename = source_origin.package_filename
            row = WriterTemplateRow(org_id=ctx.org_id, name=source.name, content=source.content)
            session.add(row)
            session.flush()
            if source_origin is not None:
                session.add(
                    WriterTemplateOriginRow(
                        org_id=ctx.org_id,
                        template_id=row.id,
                        provider=source_origin.provider,
                        source_url=source_origin.source_url,
                        upstream_url=source_origin.upstream_url,
                        author=source_origin.author,
                        license_name=source_origin.license_name,
                        license_url=source_origin.license_url,
                        license_status=source_origin.license_status,
                        rights_confirmed=source_origin.rights_confirmed,
                        package_filename=source_origin.package_filename,
                        package_sha256=source_origin.package_sha256,
                        byte_size=source_origin.byte_size,
                        file_count=source_origin.file_count,
                    )
                )
            if package is not None:
                target = _writer_template_package_path(row.id, package_filename, create=True)
                try:
                    target.write_bytes(package)
                except OSError as exc:
                    raise HTTPException(
                        503, "the shared template package could not be stored"
                    ) from exc
            return {
                "id": row.id,
                "name": row.name,
                "chars": len(row.content),
                "updated_at": row.updated_at.isoformat(),
                "origin": _template_origin_json(source_origin),
            }

    @router.post("/writer/templates/{template_id}/share", status_code=201)
    def share_writer_template(
        template_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Create or return the single active share link for an owned template."""
        with db_session() as session:
            template = session.get(WriterTemplateRow, template_id)
            if template is None or template.org_id != ctx.org_id:
                raise HTTPException(404, "template not found")
            share = session.scalar(
                select(WriterTemplateShareRow).where(
                    WriterTemplateShareRow.template_id == template.id
                )
            )
            if share is None:
                share = WriterTemplateShareRow(
                    org_id=ctx.org_id, template_id=template.id, created_by=ctx.user_id
                )
                session.add(share)
                session.flush()
            return {
                "token": share.token,
                "name": template.name,
                "created_at": share.created_at.isoformat(),
            }

    @router.delete("/writer/templates/{template_id}/share")
    def revoke_writer_template_share(
        template_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            template = session.get(WriterTemplateRow, template_id)
            if template is None or template.org_id != ctx.org_id:
                raise HTTPException(404, "template not found")
            share = session.scalar(
                select(WriterTemplateShareRow).where(
                    WriterTemplateShareRow.template_id == template.id
                )
            )
            if share is not None:
                session.delete(share)
        return {"ok": True}

    @router.delete("/writer/templates/{template_id}")
    def delete_writer_template(
        template_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = session.get(WriterTemplateRow, template_id)
            if row is None or row.org_id != ctx.org_id:
                raise HTTPException(404, "template not found")
            share = session.scalar(
                select(WriterTemplateShareRow).where(
                    WriterTemplateShareRow.template_id == template_id
                )
            )
            if share is not None:
                session.delete(share)
            origin = session.scalar(
                select(WriterTemplateOriginRow).where(
                    WriterTemplateOriginRow.template_id == template_id
                )
            )
            if origin is not None:
                session.delete(origin)
            session.delete(row)
        directory = _writer_template_dir(template_id)
        if directory.exists():
            shutil.rmtree(directory)
        return {"ok": True}

    return router

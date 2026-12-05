"""Writing service: compile routes (4 operations under /writer)."""

import io
import re
import zipfile
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.extraction import get_extraction
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.writer import (
    _owned_writer_doc,
    _source_bibliography,
    _writer_assets_dir,
    _writer_sources,
    _writer_works,
)
from sixsentences_server.api.writing.helpers import _create_project_snapshot, _writer_pdf_path
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import Run, WriterFileRow, db_session
from sixsentences_server.core.models import PrismaCounts
from sixsentences_server.jobs import enqueue_job
from sixsentences_server.reporting.exports import to_bibtex
from sixsentences_server.reporting.extraction import render_extraction_tex
from sixsentences_server.reporting.methods import render_methods
from sixsentences_server.writer.artifacts import methods_paragraph_tex, prisma_flow_tikz


def build_router(ctx: AppContext) -> APIRouter:
    """Register the compile routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/writer/{doc_id}/project.zip")
    def writer_project_archive(doc_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        """Export the complete, portable LaTeX project."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            works = _writer_works(session, ctx, list(doc.run_ids or []))
            sources = _writer_sources(session, doc.id)
            files = session.scalars(
                select(WriterFileRow).where(WriterFileRow.document_id == doc.id)
            ).all()
            resolved_id = doc.id
            title = doc.title
            main = doc.content
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("main.tex", main)
            archive.writestr("references.bib", to_bibtex(works) + _source_bibliography(sources))
            for row in files:
                archive.writestr(row.path, row.content)
            assets_root = _writer_assets_dir(resolved_id)
            for asset in assets_root.rglob("*"):
                if asset.is_file():
                    archive.write(asset, asset.relative_to(assets_root).as_posix())
        slug = re.sub("[^a-z0-9]+", "-", title.lower()).strip("-") or "manuscript"
        return Response(
            content=output.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{slug}.zip"'},
        )

    @router.post("/writer/{doc_id}/compile", status_code=202)
    def compile_writer_document(
        doc_id: str,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Schedule a compile. Runs in the background — tectonic's first run
        downloads LaTeX packages and can take minutes, which must never hold
        an HTTP request hostage. The content is snapshotted first (the
        writing ledger); poll the document for ok/error."""
        from sixsentences_server.api.writing.jobs import _execute_writer_compile

        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx, minimum="editor")
            if doc.compile_status == "running":
                raise HTTPException(409, "a compile is already running")
            _create_project_snapshot(session, doc, "compile", created_by=ctx.user_id)
            doc.compile_status = "running"
            doc.compile_log = ""
            resolved_id = doc.id
        enqueue_job(background, _execute_writer_compile, resolved_id, queue_org_id=ctx.org_id)
        return {"scheduled": True}

    @router.get("/writer/{doc_id}/pdf")
    def writer_pdf(doc_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            resolved_id = doc.id
            compile_status = doc.compile_status
        if compile_status != "ok":
            raise HTTPException(409, "the manuscript source needs a fresh compile")
        path = _writer_pdf_path(resolved_id)
        if not path.exists():
            raise HTTPException(404, "no compiled PDF yet")
        return Response(content=path.read_bytes(), media_type="application/pdf")

    @router.get("/writer/{doc_id}/artifacts/{kind}")
    def writer_artifact(
        doc_id: str, kind: str, run: int, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """A paper-ready LaTeX snippet from a linked run's audited record:
        the evidence table (booktabs), the methods paragraph, or the
        PRISMA 2020 flow as TikZ. Inserted at the cursor by the editor."""
        with db_session() as session:
            doc = _owned_writer_doc(session, doc_id, ctx)
            if run not in list(doc.run_ids or []):
                raise HTTPException(404, "Link that search to the document first.")
            run_row = session.get(Run, run)
            if run_row is None or run_row.org_id != ctx.org_id:
                raise HTTPException(404, "run not found")
            if kind == "methods":
                latex = methods_paragraph_tex(render_methods(session, run_row), run_row.public_id)
            elif kind == "prisma":
                counts = PrismaCounts(**run_row.prisma) if run_row.prisma else PrismaCounts()
                latex = prisma_flow_tikz(counts, run_row.public_id)
            elif kind == "evidence":
                latex = ""
            else:
                raise HTTPException(404, "unknown artifact")
        if kind == "evidence":
            table = get_extraction(str(run), ctx)
            if not table["rows"]:
                raise HTTPException(
                    404,
                    "No evidence table for this search yet. Build it on the run's Evidence tab first.",
                )
            latex = render_extraction_tex(table["fields"], table["rows"])
        return {"kind": kind, "latex": latex}

    return router

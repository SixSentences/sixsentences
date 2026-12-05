"""Writing service: jobs helpers."""

import tempfile
from pathlib import Path

from sqlalchemy import select

from sixsentences_server.config import get_settings
from sixsentences_server.core.db import (
    WriterAssetRow,
    WriterDocumentRow,
    WriterFileRow,
    WriterSourceRow,
    db_session,
)
from sixsentences_server.core.models import WorkRecord
from sixsentences_server.reporting.exports import to_bibtex, works_for_run
from sixsentences_server.writer.service import compile_document


def _execute_writer_compile(doc_id: int) -> None:
    """Background task: compile a Writer document with the configured engine
    and persist the outcome (status, log tail, PDF on disk)."""
    settings = get_settings()
    with db_session() as session:
        doc = session.get(WriterDocumentRow, doc_id)
        if doc is None:
            return
        works: dict[str, WorkRecord] = {}
        for run_id in list(doc.run_ids or []):
            for work in works_for_run(session, run_id, included_only=True, org_id=doc.org_id):
                works.setdefault(work.id, work)
        content = doc.content
        source_revision = doc.revision
        asset_names = list(
            session.scalars(
                select(WriterAssetRow.filename).where(WriterAssetRow.document_id == doc_id)
            ).all()
        )
        source_file_rows = session.scalars(
            select(WriterFileRow).where(WriterFileRow.document_id == doc_id)
        ).all()
        text_files = {row.path: row.content for row in source_file_rows}
        source_file_revisions = {row.id: (row.path, row.revision) for row in source_file_rows}
        source_bib = "\n\n".join(
            row.bibtex.strip()
            for row in session.scalars(
                select(WriterSourceRow).where(WriterSourceRow.document_id == doc_id)
            ).all()
            if row.bibtex
        )
    assets_dir = settings.data_dir / "writer" / str(doc_id) / "assets"
    files: dict[str, bytes] = {}
    for name in asset_names:
        path = assets_dir / name
        if path.exists():
            files[name] = path.read_bytes()
    result = compile_document(
        content,
        to_bibtex(list(works.values())) + (source_bib + "\n" if source_bib else ""),
        command=settings.tectonic_cmd,
        files=files,
        text_files=text_files,
    )
    with db_session() as session:
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        doc = session.scalar(
            select(WriterDocumentRow)
            .where(WriterDocumentRow.id == doc_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if doc is None:
            return
        current_file_rows = session.scalars(
            select(WriterFileRow)
            .where(WriterFileRow.document_id == doc_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        current_file_revisions = {row.id: (row.path, row.revision) for row in current_file_rows}
        if doc.revision != source_revision or current_file_revisions != source_file_revisions:
            return
        pdf_bytes = result.pdf
        compiled = bool(result.ok and pdf_bytes)
        doc.compile_status = "ok" if compiled else "error"
        doc.compile_log = result.log_tail
        directory = settings.data_dir / "writer"
        directory.mkdir(parents=True, exist_ok=True)
        pdf_path = directory / f"{doc_id}.pdf"
        synctex_path = directory / f"{doc_id}.synctex.gz"
        if compiled:
            assert pdf_bytes is not None
            with tempfile.NamedTemporaryFile(
                dir=directory, prefix=f".{doc_id}.", suffix=".pdf.tmp", delete=False
            ) as handle:
                handle.write(pdf_bytes)
                pending_pdf = Path(handle.name)
            pending_pdf.replace(pdf_path)
            if result.synctex:
                with tempfile.NamedTemporaryFile(
                    dir=directory,
                    prefix=f".{doc_id}.",
                    suffix=".synctex.tmp",
                    delete=False,
                ) as handle:
                    handle.write(result.synctex)
                    pending_synctex = Path(handle.name)
                pending_synctex.replace(synctex_path)
            else:
                synctex_path.unlink(missing_ok=True)
        else:
            pdf_path.unlink(missing_ok=True)
            synctex_path.unlink(missing_ok=True)

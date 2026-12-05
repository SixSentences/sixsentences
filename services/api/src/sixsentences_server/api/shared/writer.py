"""Writer helpers used by several services; they become service APIs once databases separate."""

import hashlib
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    WriterAssetRow,
    WriterCollaboratorRow,
    WriterDocumentRow,
    WriterFileRow,
    WriterSourceRow,
)
from sixsentences_server.core.models import WorkRecord
from sixsentences_server.reporting.exports import to_bibtex, works_for_run

_WRITER_ROLE_RANK = {"viewer": 0, "reviewer": 1, "editor": 2, "owner": 3}


def _writer_role(session: Session, doc: WriterDocumentRow, ctx: AuthContext) -> str | None:
    """Resolve the caller's document role without widening tenant access.

    Workspace owners and manuscript creators own the document. Every other
    workspace member needs an explicit manuscript role, matching the
    project-specific sharing model researchers already know from LaTeX
    collaboration tools.
    """
    if ctx.role == "owner" or doc.created_by == ctx.user_id:
        return "owner"
    override = session.scalar(
        select(WriterCollaboratorRow).where(
            WriterCollaboratorRow.document_id == doc.id,
            WriterCollaboratorRow.user_id == ctx.user_id,
        )
    )
    return override.role if override is not None else None


def _owned_writer_doc(
    session: Session, doc_id: str, ctx: AuthContext, *, minimum: str = "viewer"
) -> WriterDocumentRow:
    """Resolve by opaque public_id (URLs), falling back to the int key
    (older clients). Either way access stays session + org gated."""
    doc = session.scalar(select(WriterDocumentRow).where(WriterDocumentRow.public_id == doc_id))
    if doc is None and doc_id.isdigit():
        doc = session.get(WriterDocumentRow, int(doc_id))
    if doc is None or doc.org_id != ctx.org_id:
        raise HTTPException(404, "document not found")
    role = _writer_role(session, doc, ctx)
    if role is None:
        raise HTTPException(404, "document not found")
    if _WRITER_ROLE_RANK[role] < _WRITER_ROLE_RANK[minimum]:
        raise HTTPException(403, f"{minimum} manuscript access required; your role is {role}")
    return doc


def _writer_works(session: Session, ctx: AuthContext, run_ids: list[int]) -> list[WorkRecord]:
    works: dict[str, WorkRecord] = {}
    for run_id in run_ids:
        for work in works_for_run(session, run_id, included_only=True, org_id=ctx.org_id):
            works.setdefault(work.id, work)
    return list(works.values())


def _writer_sources(session: Session, document_id: int) -> list[WriterSourceRow]:
    return list(
        session.scalars(
            select(WriterSourceRow)
            .where(WriterSourceRow.document_id == document_id)
            .order_by(WriterSourceRow.id)
        ).all()
    )


def _source_bibliography(rows: list[WriterSourceRow]) -> str:
    return "\n\n".join(row.bibtex.strip() for row in rows if row.bibtex) + ("\n" if rows else "")


def _writer_assets_dir(doc_id: int) -> Path:
    directory = get_settings().data_dir / "writer" / str(doc_id) / "assets"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _writer_project_files(session: Session, doc: WriterDocumentRow) -> dict[str, str]:
    files = {"main.tex": doc.content}
    files.update(
        {
            row.path: row.content
            for row in session.scalars(
                select(WriterFileRow).where(WriterFileRow.document_id == doc.id)
            ).all()
        }
    )
    return files


def _repository_writer_compile_snapshot(
    session: Session, *, doc: WriterDocumentRow, ctx: AuthContext
) -> tuple[dict[str, str], str, dict[str, bytes], str]:
    """Snapshot every compile input and return a content fingerprint."""
    project_files = _writer_project_files(session, doc)
    works = _writer_works(session, ctx, list(doc.run_ids or []))
    sources = _writer_sources(session, doc.id)
    bibliography = to_bibtex(works) + _source_bibliography(sources)
    asset_rows = session.scalars(
        select(WriterAssetRow).where(WriterAssetRow.document_id == doc.id)
    ).all()
    assets_dir = _writer_assets_dir(doc.id)
    asset_files = {
        asset.filename: (assets_dir / asset.filename).read_bytes()
        for asset in asset_rows
        if (assets_dir / asset.filename).exists()
    }
    digest = hashlib.sha256(b"repository-prose-compile-v1\x00")

    def absorb(label: str, value: bytes) -> None:
        encoded_label = label.encode("utf-8")
        digest.update(len(encoded_label).to_bytes(8, "big"))
        digest.update(encoded_label)
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)

    for path in sorted(project_files):
        absorb(f"text:{path}", project_files[path].encode("utf-8"))
    absorb("bibliography", bibliography.encode("utf-8"))
    for filename in sorted(asset_files):
        absorb(f"asset:{filename}", asset_files[filename])
    return (project_files, bibliography, asset_files, digest.hexdigest())

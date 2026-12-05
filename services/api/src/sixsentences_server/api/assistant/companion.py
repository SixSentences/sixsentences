"""Assistant service: companion routes (9 operations under /companion)."""

import base64
import binascii
import copy
import hashlib
import json
import re
import secrets
import threading
import unicodedata
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.pdf import extract_page_text
from sixsentences_server.acquisition.store import LocalDocumentStore
from sixsentences_server.api.assistant.chat import (
    active_chat_turn,
    chat_turn_status,
    follow_chat_turn,
    get_chat,
    latest_chat_turn,
    stop_chat_turn,
    stream_chat,
)
from sixsentences_server.api.assistant.helpers import ChatRequest, ChatSelection
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.documents import DocumentCreate, _ingest_request
from sixsentences_server.api.shared.entitlements import _require_capability
from sixsentences_server.api.shared.http import _rate_limit_allowed
from sixsentences_server.api.shared.projects import _owned_project
from sixsentences_server.api.shared.runs import _attach_documents
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import CompanionPaperChatReceiptRow, DocumentRow, Run, db_session
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.core.models import RunStatus
from sixsentences_server.core.plans import Capability
from sixsentences_server.core.ratelimit import build_rate_limiter
from sixsentences_server.evals.quality import current_git_revision

_companion_paper_upload_limiter = build_rate_limiter(
    "companion-paper-upload", max_hits=6, window_seconds=60.0
)


_companion_paper_upload_slots = threading.BoundedSemaphore(2)


def _companion_paper_upload_slot() -> Iterator[None]:
    """Bound decoded local-PDF memory across concurrent Companion requests."""
    if not _companion_paper_upload_slots.acquire(blocking=False):
        raise HTTPException(
            503,
            {
                "code": "companion_upload_busy",
                "message": "Paper upload capacity is busy. Please retry shortly.",
            },
            headers={"Retry-After": "3"},
        )
    try:
        yield
    finally:
        _companion_paper_upload_slots.release()


def _companion_paper_upload_rate_key(ctx: AuthContext) -> str:
    """Namespace per-org limits by deployment without exposing its DB URL."""
    deployment = hashlib.sha256(get_settings().resolved_database_url.encode("utf-8")).hexdigest()[
        :16
    ]
    return f"{deployment}:org:{ctx.org_id}"


def _abandon_companion_paper_reservation(
    ctx: AuthContext, client_request_id: str, payload_sha256: str, claim_token: str
) -> None:
    """Release only the exact upload claim owned by the failed worker."""
    with db_session() as session:
        session.execute(
            delete(CompanionPaperChatReceiptRow).where(
                CompanionPaperChatReceiptRow.org_id == ctx.org_id,
                CompanionPaperChatReceiptRow.user_id == ctx.user_id,
                CompanionPaperChatReceiptRow.client_request_id == client_request_id,
                CompanionPaperChatReceiptRow.payload_sha256 == payload_sha256,
                CompanionPaperChatReceiptRow.claim_token == claim_token,
                CompanionPaperChatReceiptRow.status == "processing",
                CompanionPaperChatReceiptRow.run_id.is_(None),
            )
        )


class CompanionPaperChatCreate(BaseModel):
    """One explicitly confirmed local PDF opened as a private paper chat."""

    client_request_id: str = Field(min_length=8, max_length=100, pattern="^[A-Za-z0-9_.:-]+$")
    filename: str = Field(min_length=1, max_length=300)
    content_base64: str = Field(min_length=1, max_length=35000000)
    sha256: str = Field(pattern="^[A-Fa-f0-9]{64}$")
    project_id: int | None = None


class CompanionPaperSelection(BaseModel):
    """A passage selected in the local PDF viewer, never a document id."""

    model_config = ConfigDict(extra="forbid")
    page: int = Field(ge=1, le=2000)
    quote: str = Field(min_length=3, max_length=1200)


class CompanionPaperTurnCreate(BaseModel):
    turn_id: str = Field(min_length=8, max_length=64, pattern="^[A-Za-z0-9][A-Za-z0-9_-]+$")
    question: str = Field(min_length=1, max_length=4000)
    selection: CompanionPaperSelection | None = None
    model: str | None = Field(default=None, max_length=60)


MAX_COMPANION_PAPER_BYTES = 25 * 1024**2


def _paper_chat_receipt_statement(
    ctx: AuthContext, client_request_id: str, *, for_update: bool = False
) -> Any:
    statement = select(CompanionPaperChatReceiptRow).where(
        CompanionPaperChatReceiptRow.org_id == ctx.org_id,
        CompanionPaperChatReceiptRow.user_id == ctx.user_id,
        CompanionPaperChatReceiptRow.client_request_id == client_request_id,
    )
    return statement.with_for_update() if for_update else statement


def _owned_companion_paper_chat(
    session: Session, chat_id: str, ctx: AuthContext
) -> tuple[Run, CompanionPaperChatReceiptRow, DocumentRow]:
    run = session.scalar(select(Run).where(Run.public_id == chat_id, Run.org_id == ctx.org_id))
    if run is None or not _run_visible_to_user(run, ctx.user_id):
        raise HTTPException(404, "paper chat not found")
    config = dict(run.config or {})
    if config.get("surface") != "companion_paper":
        raise HTTPException(404, "paper chat not found")
    receipt = session.scalar(
        select(CompanionPaperChatReceiptRow).where(
            CompanionPaperChatReceiptRow.org_id == ctx.org_id,
            CompanionPaperChatReceiptRow.user_id == ctx.user_id,
            CompanionPaperChatReceiptRow.run_id == run.id,
            CompanionPaperChatReceiptRow.status == "ready",
        )
    )
    if receipt is None or receipt.chat_document_id is None:
        raise HTTPException(404, "paper chat not found")
    document = session.get(DocumentRow, receipt.chat_document_id)
    if (
        document is None
        or document.org_id != ctx.org_id
        or document.run_id != run.id
        or (not document.checksum)
        or (not document.storage_path)
    ):
        raise HTTPException(404, "paper chat PDF is unavailable")
    return (run, receipt, document)


def _paper_chat_result(run: Run, receipt: CompanionPaperChatReceiptRow) -> dict[str, Any]:
    result = copy.deepcopy(dict(receipt.result or {}))
    if not result:
        raise HTTPException(409, "paper chat is still being prepared; retry")
    chat = dict(result.get("chat") or {})
    chat.update(
        {
            "id": run.public_id,
            "title": run.title or run.question,
            "web_url": f"{get_settings().app_url}/r/{run.public_id}",
        }
    )
    result["chat"] = chat
    return result


def _companion_paper_selection(
    document: DocumentRow, selection: CompanionPaperSelection
) -> ChatSelection:
    content = LocalDocumentStore(get_settings().documents_dir).get(document.checksum or "")
    page_text = (
        extract_page_text(content, selection.page)
        if content is not None and content[:5] == b"%PDF-"
        else None
    )
    if page_text is None:
        raise HTTPException(422, "the selected PDF page is unavailable")

    def normalized(value: str) -> str:
        translation: dict[int, str] = {
            ord("“"): '"',
            ord("”"): '"',
            ord("–"): "-",
            ord("—"): "-",
            ord("\xad"): "",
        }
        folded = unicodedata.normalize("NFKC", value).translate(translation)
        folded = re.sub("-\\s+", "", folded).replace("-", "")
        return re.sub("\\s+", " ", folded).strip().casefold()

    quote = normalized(selection.quote)
    if not quote or quote not in normalized(page_text):
        raise HTTPException(
            422,
            {
                "code": "selection_not_on_page",
                "message": "The selected passage was not found on the claimed PDF page.",
            },
        )
    return ChatSelection(document_id=document.id, page=selection.page, quote=selection.quote)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the companion routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/companion/paper-chats", status_code=201)
    def create_companion_paper_chat(
        body: CompanionPaperChatCreate,
        response: Response,
        ctx: AuthContext = Depends(require_auth),
        _upload_slot: None = Depends(_companion_paper_upload_slot),
    ) -> dict[str, Any]:
        del _upload_slot
        if not _rate_limit_allowed(
            _companion_paper_upload_limiter, _companion_paper_upload_rate_key(ctx)
        ):
            raise HTTPException(
                429,
                {
                    "code": "companion_upload_rate_limited",
                    "message": "Too many paper uploads. Please retry in one minute.",
                },
                headers={"Retry-After": "60"},
            )
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "content_base64 is not valid base64") from exc
        if len(content) > MAX_COMPANION_PAPER_BYTES:
            raise HTTPException(413, "Companion PDFs are limited to 25 MiB")
        body.content_base64 = ""
        if content[:5] != b"%PDF-":
            raise HTTPException(422, "Companion paper chats accept PDF bytes only")
        checksum = hashlib.sha256(content).hexdigest()
        if not secrets.compare_digest(checksum, body.sha256.lower()):
            raise HTTPException(422, "PDF checksum does not match the confirmed bytes")
        payload_sha256 = hashlib.sha256(
            json.dumps(
                {
                    "filename": body.filename,
                    "project_id": body.project_id,
                    "sha256": checksum,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        now = datetime.now(UTC)
        claim_token = secrets.token_urlsafe(24)
        claimed = False
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            _require_capability(session, ctx, Capability.RESEARCH_STUDIO)
            if body.project_id is not None:
                _owned_project(session, body.project_id, ctx)
            receipt = session.scalar(
                _paper_chat_receipt_statement(
                    ctx,
                    body.client_request_id,
                    for_update=session.get_bind().dialect.name != "sqlite",
                )
            )
            if receipt is not None:
                if not secrets.compare_digest(receipt.payload_sha256, payload_sha256):
                    raise HTTPException(
                        409, "client_request_id was already used for different content"
                    )
                if receipt.status == "ready" and receipt.run_id is not None:
                    run = session.get(Run, receipt.run_id)
                    if run is None or not _run_visible_to_user(run, ctx.user_id):
                        raise HTTPException(404, "paper chat not found")
                    response.status_code = 200
                    return _paper_chat_result(run, receipt)
                updated_at = receipt.updated_at
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=UTC)
                if now - updated_at < timedelta(minutes=5):
                    raise HTTPException(
                        409,
                        {
                            "code": "paper_chat_processing",
                            "message": "This paper chat is still being prepared; retry shortly.",
                        },
                    )
                receipt.updated_at = now
                receipt.claim_token = claim_token
                receipt.status = "processing"
                receipt.result = {}
                claimed = True
            else:
                receipt = CompanionPaperChatReceiptRow(
                    org_id=ctx.org_id,
                    user_id=ctx.user_id,
                    client_request_id=body.client_request_id,
                    payload_sha256=payload_sha256,
                    claim_token=claim_token,
                    status="processing",
                    result={},
                )
                session.add(receipt)
                try:
                    session.flush()
                except IntegrityError as exc:
                    session.rollback()
                    raced = session.scalar(
                        _paper_chat_receipt_statement(ctx, body.client_request_id)
                    )
                    if raced is None:
                        raise HTTPException(409, "paper chat reservation raced; retry") from exc
                    if not secrets.compare_digest(raced.payload_sha256, payload_sha256):
                        raise HTTPException(
                            409,
                            "client_request_id was already used for different content",
                        ) from exc
                    raise HTTPException(
                        409,
                        {
                            "code": "paper_chat_processing",
                            "message": "This paper chat is still being prepared; retry shortly.",
                        },
                    ) from exc
                claimed = True
        if not claimed:
            raise HTTPException(409, "paper chat reservation was not acquired")
        try:
            upload = _ingest_request(
                DocumentCreate(filename=body.filename, project_id=body.project_id),
                ctx,
                None,
                predecoded_content=content,
            )
            with db_session() as session:
                if session.get_bind().dialect.name == "sqlite":
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                receipt = session.scalar(
                    _paper_chat_receipt_statement(
                        ctx,
                        body.client_request_id,
                        for_update=session.get_bind().dialect.name != "sqlite",
                    )
                )
                if (
                    receipt is None
                    or not secrets.compare_digest(receipt.payload_sha256, payload_sha256)
                    or (not secrets.compare_digest(receipt.claim_token, claim_token))
                ):
                    raise HTTPException(409, "paper chat reservation was lost")
                library_document = session.get(DocumentRow, int(upload["id"]))
                if (
                    library_document is None
                    or library_document.org_id != ctx.org_id
                    or library_document.run_id is not None
                    or (not library_document.checksum)
                ):
                    raise HTTPException(409, "Library PDF could not be prepared")
                title = str(upload.get("title") or body.filename).strip() or body.filename
                run = Run(
                    org_id=ctx.org_id,
                    project_id=body.project_id,
                    question=f"Discuss this paper: {title}",
                    title=title[:300],
                    status=RunStatus.COMPLETED.value,
                    config={
                        "mode": "ask",
                        "model": "auto",
                        "language": ctx.language,
                        "git_revision": current_git_revision(),
                        "surface": "companion_paper",
                        "owner_user_id": ctx.user_id,
                        "library_document_id": library_document.id,
                        "upload_client_request_id": body.client_request_id,
                        "upload_payload_sha256": payload_sha256,
                    },
                    finished_at=now,
                )
                session.add(run)
                session.flush()
                _attach_documents(session, ctx, run.id, [library_document.id])
                chat_document = session.scalar(
                    select(DocumentRow)
                    .where(
                        DocumentRow.org_id == ctx.org_id,
                        DocumentRow.run_id == run.id,
                        DocumentRow.checksum == library_document.checksum,
                    )
                    .order_by(DocumentRow.id.desc())
                )
                if chat_document is None:
                    raise HTTPException(409, "paper chat document could not be attached")
                run.config = {
                    **dict(run.config or {}),
                    "chat_document_id": chat_document.id,
                }
                metadata_fields_added = sorted(
                    {str(field) for field in upload.get("metadata_fields_added") or []}
                )
                warnings = sorted({str(code) for code in upload.get("warnings") or []})
                status = (
                    "metadata_enriched"
                    if upload.get("deduplicated") and metadata_fields_added
                    else "already_saved"
                    if upload.get("deduplicated")
                    else "created"
                )
                result = {
                    "client_request_id": body.client_request_id,
                    "status": status,
                    "paper": {
                        "library_document_id": library_document.id,
                        "chat_document_id": chat_document.id,
                        "title": title,
                        "work_id": library_document.work_id,
                        "verified": bool(upload.get("verified")),
                        "text_status": library_document.text_status,
                        "byte_size": library_document.byte_size,
                        "metadata_fields_added": metadata_fields_added,
                        "warnings": warnings,
                    },
                    "chat": {
                        "id": run.public_id,
                        "title": run.title or run.question,
                        "web_url": f"{get_settings().app_url}/r/{run.public_id}",
                    },
                }
                receipt.status = "ready"
                receipt.run_id = run.id
                receipt.library_document_id = library_document.id
                receipt.chat_document_id = chat_document.id
                receipt.result = result
                receipt.updated_at = datetime.now(UTC)
                session.flush()
                response.status_code = 201 if status == "created" else 200
                return result
        except Exception:
            _abandon_companion_paper_reservation(
                ctx, body.client_request_id, payload_sha256, claim_token
            )
            raise

    @router.get("/companion/paper-chats/{chat_id}")
    def get_companion_paper_chat(
        chat_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            run, receipt, _document = _owned_companion_paper_chat(session, chat_id, ctx)
            return _paper_chat_result(run, receipt)

    @router.get("/companion/paper-chats/{chat_id}/history")
    def companion_paper_chat_history(
        chat_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            _owned_companion_paper_chat(session, chat_id, ctx)
        return get_chat(chat_id, ctx)

    @router.post("/companion/paper-chats/{chat_id}/turns/stream")
    def stream_companion_paper_chat_turn(
        chat_id: str,
        body: CompanionPaperTurnCreate,
        ctx: AuthContext = Depends(require_auth),
    ) -> StreamingResponse:
        with db_session() as session:
            _require_capability(session, ctx, Capability.RESEARCH_STUDIO)
            _run, _receipt, document = _owned_companion_paper_chat(session, chat_id, ctx)
            selection = (
                _companion_paper_selection(document, body.selection)
                if body.selection is not None
                else None
            )
        return stream_chat(
            chat_id,
            ChatRequest(
                turn_id=body.turn_id,
                question=body.question,
                selection=selection,
                model=body.model,
            ),
            ctx,
        )

    @router.get("/companion/paper-chats/{chat_id}/turns/active")
    def active_companion_paper_chat_turn(
        chat_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any] | None:
        with db_session() as session:
            _owned_companion_paper_chat(session, chat_id, ctx)
        return active_chat_turn(chat_id, ctx)

    @router.get("/companion/paper-chats/{chat_id}/turns/latest")
    def latest_companion_paper_chat_turn(
        chat_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any] | None:
        with db_session() as session:
            _owned_companion_paper_chat(session, chat_id, ctx)
        return latest_chat_turn(chat_id, ctx)

    @router.get("/companion/paper-chats/{chat_id}/turns/{turn_id}")
    def companion_paper_chat_turn_status(
        chat_id: str, turn_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            _owned_companion_paper_chat(session, chat_id, ctx)
        return chat_turn_status(chat_id, turn_id, ctx)

    @router.get("/companion/paper-chats/{chat_id}/turns/{turn_id}/events/stream")
    def follow_companion_paper_chat_turn(
        chat_id: str,
        turn_id: str,
        request: Request,
        ctx: AuthContext = Depends(require_auth),
    ) -> StreamingResponse:
        with db_session() as session:
            _owned_companion_paper_chat(session, chat_id, ctx)
        return follow_chat_turn(chat_id, turn_id, request, ctx)

    @router.post("/companion/paper-chats/{chat_id}/turns/{turn_id}/stop")
    def stop_companion_paper_chat_turn(
        chat_id: str, turn_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            _owned_companion_paper_chat(session, chat_id, ctx)
        return stop_chat_turn(chat_id, turn_id, ctx)

    return router

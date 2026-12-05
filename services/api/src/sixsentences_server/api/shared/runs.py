"""Runs helpers used by several services; they become service APIs once databases separate."""

import contextlib
import hashlib
import json
import re
from collections.abc import Sequence

from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from sixsentences_server.acquisition.upload import attach_document_to_run, is_verified_work_id
from sixsentences_server.agent.ledger import agent_turn_action_id, request_agent_turn_cancel
from sixsentences_server.api.shared.agent_turns import (
    _CREATOR_PRIVATE_AGENT_TURN_KINDS,
    _signal_agent_turn_cancel,
)
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    AgentEventRow,
    AgentTurnRow,
    BrowserCapturedPaperMetadataRow,
    BrowserCaptureReceiptRow,
    CapacityReservationRow,
    ChatMessageRow,
    ChatTurnEventRow,
    ChatTurnRow,
    CompanionPaperChatReceiptRow,
    ConversationReviewRow,
    CreditEventRow,
    DocumentAnnotationRow,
    DocumentRow,
    ExtractionRow,
    FigureRow,
    LLMCallRow,
    ProviderCostRow,
    ReportRow,
    RepositoryAnalysisRow,
    RiskOfBiasRow,
    Run,
    RunEvent,
    RunShareRow,
    ScreeningDecisionRow,
    SourceRecordRow,
    WebSourceRow,
    WorkRow,
    WriterSourceRow,
    db_session,
)
from sixsentences_server.core.db import run_visible_to_user as _run_visible_to_user
from sixsentences_server.core.entitlements import finish_ai_action
from sixsentences_server.core.notifications import fire_run_event
from sixsentences_server.core.state import mark_failed
from sixsentences_server.screening.evidence import final_decisions as canonical_final_decisions


def _owned_run(session: Session, run_id: int | str, ctx: AuthContext) -> Run:
    """Resolve a run by its opaque public id (URLs) or the integer key (API
    compatibility), scoped to the caller's org."""
    text = str(run_id)
    if text.isdigit():
        run = session.get(Run, int(text))
    else:
        run = session.scalars(select(Run).where(Run.public_id == text)).first()
    if run is None or run.org_id != ctx.org_id or (not _run_visible_to_user(run, ctx.user_id)):
        raise HTTPException(404, "run not found")
    return run


def _cancel_repository_manuscript_turns(
    session: Session, analyses: Sequence[RepositoryAnalysisRow], *, purge_terminal: bool
) -> None:
    """Fence creator-private prose/proposal work before source erasure."""
    resource_ids = {row.public_id for row in analyses}
    if not resource_ids:
        return
    turns = list(
        session.scalars(
            select(AgentTurnRow)
            .where(
                AgentTurnRow.org_id.in_({row.org_id for row in analyses}),
                AgentTurnRow.resource_kind.in_(_CREATOR_PRIVATE_AGENT_TURN_KINDS),
                AgentTurnRow.resource_id.in_(resource_ids),
            )
            .order_by(AgentTurnRow.id)
            .with_for_update()
        ).all()
    )
    for turn in turns:
        if turn.status in {"queued", "running", "cancel_requested"}:
            _signal_agent_turn_cancel(turn.org_id, turn.turn_id)
            request_agent_turn_cancel(session, turn.id)
            finish_ai_action(
                session,
                agent_turn_action_id(turn.org_id, turn.turn_id),
                status="cancelled",
            )
    if purge_terminal and turns:
        turn_ids = [turn.id for turn in turns]
        session.execute(delete(AgentEventRow).where(AgentEventRow.turn_id.in_(turn_ids)))
        session.execute(delete(AgentTurnRow).where(AgentTurnRow.id.in_(turn_ids)))


def _delete_run_rows(session: Session, run: Run) -> set[str]:
    """Delete a run and its tenant-scoped rows. Shared works stay (they are
    global records), and LLM spend is kept for local usage auditing with the run reference
    detached."""
    session.execute(update(LLMCallRow).where(LLMCallRow.run_id == run.id).values(run_id=None))
    session.execute(
        update(ProviderCostRow).where(ProviderCostRow.run_id == run.id).values(run_id=None)
    )
    session.execute(
        update(CreditEventRow).where(CreditEventRow.run_id == run.id).values(run_id=None)
    )
    session.execute(
        update(FigureRow).where(FigureRow.context_run_id == run.id).values(context_run_id=None)
    )
    reservations = session.scalars(
        select(CapacityReservationRow).where(CapacityReservationRow.run_id == run.id)
    ).all()
    for reservation in reservations:
        if reservation.status == "active":
            finish_ai_action(session, reservation.action_id, status="deleted")
        reservation.run_id = None
    session.execute(
        delete(CompanionPaperChatReceiptRow).where(CompanionPaperChatReceiptRow.run_id == run.id)
    )
    run_documents = list(
        session.scalars(select(DocumentRow).where(DocumentRow.run_id == run.id)).all()
    )
    document_ids = [document.id for document in run_documents]
    candidate_checksums = {document.checksum for document in run_documents if document.checksum}
    if document_ids:
        session.execute(
            update(WriterSourceRow)
            .where(WriterSourceRow.source_document_id.in_(document_ids))
            .values(source_document_id=None)
        )
        session.execute(
            delete(DocumentAnnotationRow).where(DocumentAnnotationRow.document_id.in_(document_ids))
        )
        session.execute(
            delete(BrowserCaptureReceiptRow).where(
                BrowserCaptureReceiptRow.org_id == run.org_id,
                BrowserCaptureReceiptRow.document_id.in_(document_ids),
            )
        )
        session.execute(
            delete(BrowserCapturedPaperMetadataRow).where(
                BrowserCapturedPaperMetadataRow.org_id == run.org_id,
                BrowserCapturedPaperMetadataRow.document_id.in_(document_ids),
            )
        )
    for model in (
        RunEvent,
        ScreeningDecisionRow,
        SourceRecordRow,
        DocumentRow,
        WebSourceRow,
        ConversationReviewRow,
        ChatTurnEventRow,
        ChatTurnRow,
        ChatMessageRow,
        ReportRow,
        ExtractionRow,
        RiskOfBiasRow,
        RunShareRow,
    ):
        session.execute(delete(model).where(model.run_id == run.id))
    session.delete(run)
    session.flush()
    return {
        checksum
        for checksum in candidate_checksums
        if not session.scalar(
            select(func.count()).select_from(DocumentRow).where(DocumentRow.checksum == checksum)
        )
    }


def _attach_documents(
    session: Session, ctx: AuthContext, run_id: int, document_ids: list[int]
) -> None:
    """Attach Library documents without transferring their ownership.

    A Library row is durable workspace data and can feed several chats. Each
    run therefore receives its own acquisition-ledger clone; deleting or
    reusing one chat can never move or destroy the original Library item.
    """
    for document_id in dict.fromkeys(document_ids):
        library_doc = session.get(DocumentRow, document_id)
        if library_doc is None or library_doc.org_id != ctx.org_id:
            raise HTTPException(404, f"document {document_id} not found")
        if library_doc.run_id is not None:
            raise HTTPException(404, f"document {document_id} not found")
        run = session.get(Run, run_id)
        if run is None or run.org_id != ctx.org_id:
            raise HTTPException(404, "run not found")
        captured = session.scalar(
            select(BrowserCapturedPaperMetadataRow).where(
                BrowserCapturedPaperMetadataRow.org_id == ctx.org_id,
                BrowserCapturedPaperMetadataRow.document_id == library_doc.id,
            )
        )
        doc = DocumentRow(
            org_id=library_doc.org_id,
            run_id=None,
            project_id=run.project_id,
            folder=library_doc.folder,
            work_id=library_doc.work_id,
            status=library_doc.status,
            source=library_doc.source,
            legal_basis=library_doc.legal_basis,
            license=library_doc.license,
            version=library_doc.version,
            url=library_doc.url,
            content_type=library_doc.content_type,
            checksum=library_doc.checksum,
            byte_size=library_doc.byte_size,
            storage_path=library_doc.storage_path,
            text_status=library_doc.text_status,
            reason=library_doc.reason,
            retrieved_at=library_doc.retrieved_at,
        )
        session.add(doc)
        session.flush()
        if captured is not None and doc is not library_doc:
            session.add(
                BrowserCapturedPaperMetadataRow(
                    org_id=captured.org_id,
                    user_id=captured.user_id,
                    document_id=doc.id,
                    title=captured.title,
                    authors=list(captured.authors or []),
                    doi=captured.doi,
                    published_at=captured.published_at,
                    description=captured.description,
                    source_url=captured.source_url,
                    canonical_url=captured.canonical_url,
                    canonical_url_hash=hashlib.sha256(
                        f"run:{run_id}:{captured.canonical_url}".encode()
                    ).hexdigest(),
                    provenance={
                        **dict(captured.provenance or {}),
                        "library_document_id": library_doc.id,
                    },
                )
            )
        attach_document_to_run(session, doc, run_id)
        work = session.get(WorkRow, doc.work_id)
        title = (
            captured.title
            if captured and captured.title
            else work.title
            if work
            else "Uploaded document"
        )
        session.add(
            ChatMessageRow(
                org_id=ctx.org_id,
                run_id=run_id,
                role="tool",
                content=f"Attached {title[:70]}",
                payload={
                    "tool": "add_document",
                    "query": title,
                    "reason": "the user attached a document",
                    "results": [
                        {
                            "id": doc.work_id,
                            "title": title,
                            "verified": is_verified_work_id(doc.work_id),
                        }
                    ],
                    "document_id": doc.id,
                },
            )
        )


_GENERIC_RUN_FAILURE = "Something went wrong while running this search. Please try again; if it keeps failing, contact support."


def _public_review_reason(value: object) -> str:
    """Expose a concise rationale without provider names or leaked prompt text."""
    reason = str(value or "").strip()
    if reason.startswith("{"):
        partial_reason = re.search('"reason"\\s*:\\s*"((?:\\\\.|[^"\\\\])*)"', reason)
        if partial_reason is not None:
            with contextlib.suppress(json.JSONDecodeError):
                reason = json.loads(f'"{partial_reason.group(1)}"')
        try:
            decoded, _ = json.JSONDecoder().raw_decode(reason)
            if isinstance(decoded, dict) and decoded.get("reason"):
                reason = str(decoded["reason"]).strip()
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    reason = re.sub(
        "\\b(?:openrouter|deepseek(?:[-/][\\w.-]+)?|gemini(?:[-/][\\w.-]+)?)(?=\\s+(?:reviewer|model)\\b)",
        "automated",
        reason,
        flags=re.IGNORECASE,
    )
    return reason


_RUN_EVENTS = {
    "completed": "run.completed",
    "failed": "run.failed",
    "awaiting_protocol_approval": "run.awaiting_approval",
}


def _final_decisions(session: Session, run_id: int, org_id: int) -> dict[str, ScreeningDecisionRow]:
    return canonical_final_decisions(session, run_id, org_id)


def _recover_failed_run(session: Session, run_id: int, message: str) -> Run | None:
    """Recover and serialize failure with an acknowledged user cancellation."""
    session.rollback()
    run = session.scalar(
        select(Run)
        .where(Run.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is not None:
        mark_failed(run, message)
    return run


def _notify_run(run_id: int) -> None:
    """Fire the tenant's webhooks for the run's (committed) terminal state."""
    with db_session() as session:
        run = session.get(Run, run_id)
        if run is None:
            return
        event = _RUN_EVENTS.get(run.status)
        if event is None:
            return
        fire_run_event(
            session,
            run.org_id,
            event,
            {"run_id": run.id, "status": run.status, "prisma": run.prisma},
        )

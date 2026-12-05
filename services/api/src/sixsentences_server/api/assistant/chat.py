"""Assistant service: chat routes (11 operations under /runs)."""

import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sixsentences_server.api.assistant.helpers import ChatRequest
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.documents import _owned_document
from sixsentences_server.api.shared.entitlements import _http_402, _require_public_web_search_scope
from sixsentences_server.api.shared.http import _last_sse_event_id
from sixsentences_server.api.shared.models import _resolve_chat_model_for, _scoped_action_pool
from sixsentences_server.api.shared.runs import _owned_run
from sixsentences_server.chat.ledger import (
    append_chat_turn_event,
    append_chat_turn_event_for_row,
    chat_turn_event_for_name,
    chat_turn_events_after,
    ensure_chat_turn_terminal_event,
)
from sixsentences_server.chat.service import (
    ChatError,
    answer_question,
    chat_history,
    chat_turn_scope,
    explicit_web_research_request,
    web_citation_payload,
    web_search_topic_required,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    ChatMessageRow,
    ChatTurnRow,
    ConversationReviewRow,
    Org,
    Run,
    User,
    WorkRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    agent_tool_cost,
    charge_credits,
    check_can_ask,
    check_capability,
    check_feature,
    finish_ai_action,
    question_cost,
    question_settlement_cost,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.llm.base import LLMCancelledError, LLMConfigError
from sixsentences_server.llm.models import AUTO_ID, ChatModel, ai_unavailable_message


def _resolve_run_chat_model_for(
    session: Session, ctx: AuthContext, run: Run, requested_model_id: str | None
) -> ChatModel:
    """Resolve a turn without silently resetting its conversation model.

    A client may omit ``model`` on follow-up turns or after a reload. In that
    case the persisted run configuration, rather than browser-local state, is
    authoritative. Sending ``auto`` explicitly still switches back to the
    private Gemini default. Access policy is re-applied on every turn, including
    migration of historical OpenRouter selections to the actual private model.
    """
    configured = run.config or {}
    model_id = requested_model_id
    if model_id is None:
        model_id = str(configured.get("chat_model") or configured.get("model") or AUTO_ID)
    return _resolve_chat_model_for(session, ctx, model_id)


_CHAT_TURN_TERMINAL = frozenset({"cancelled", "completed", "failed"})


_CHAT_TURN_CANCEL_EVENTS: dict[tuple[int, int, str], threading.Event] = {}


_CHAT_TURN_CANCEL_EVENTS_LOCK = threading.Lock()


_CHAT_TURN_RECEIPT_LOCK = threading.RLock()


_CHAT_TURN_HEARTBEAT_SECONDS = 5.0


_CHAT_TURN_STALE_AFTER = timedelta(minutes=3)


_CHAT_TURN_STALE_PROBE_SECONDS = 5.0


def _chat_turn_key(org_id: int, run_id: int, turn_id: str) -> tuple[int, int, str]:
    return (org_id, run_id, turn_id)


def _chat_turn_cancel_event(org_id: int, run_id: int, turn_id: str) -> threading.Event:
    key = _chat_turn_key(org_id, run_id, turn_id)
    with _CHAT_TURN_CANCEL_EVENTS_LOCK:
        return _CHAT_TURN_CANCEL_EVENTS.setdefault(key, threading.Event())


def _release_chat_turn_cancel_event(org_id: int, run_id: int, turn_id: str) -> None:
    key = _chat_turn_key(org_id, run_id, turn_id)
    with _CHAT_TURN_CANCEL_EVENTS_LOCK:
        _CHAT_TURN_CANCEL_EVENTS.pop(key, None)


def _signal_chat_turn_cancel(org_id: int, run_id: int, turn_id: str) -> None:
    key = _chat_turn_key(org_id, run_id, turn_id)
    with _CHAT_TURN_CANCEL_EVENTS_LOCK:
        event = _CHAT_TURN_CANCEL_EVENTS.get(key)
    if event is not None:
        event.set()


def _chat_turn_action_id(org_id: int, run_id: int, turn_id: str) -> str:
    digest = hashlib.sha256(f"{org_id}:{run_id}:{turn_id}".encode()).hexdigest()
    return f"chat_{digest[:48]}"


def _chat_turn_request_hash(body: Mapping[str, Any], model_id: str) -> str:
    body = dict(body)
    if body.get("web_search_query") is None:
        body.pop("web_search_query", None)
    if body.get("web_search_notice_version") is None:
        body.pop("web_search_notice_version", None)
    canonical = json.dumps(
        {**body, "model": model_id},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _chat_turn_is_cancelled(status: str) -> bool:
    return status in {"cancel_requested", "cancelled"}


def _chat_turn_timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _chat_turn_state(row: ChatTurnRow) -> dict[str, Any]:
    """Serialize reconnect state without exposing the bound request or hash."""
    return {
        "turn_id": row.turn_id,
        "status": row.status,
        "last_event_id": row.event_count,
        "answer": row.answer if row.status in _CHAT_TURN_TERMINAL else None,
        "error_message": row.error_message if row.status == "failed" else None,
        "created_at": _chat_turn_timestamp(row.created_at),
        "started_at": _chat_turn_timestamp(row.started_at),
        "finished_at": _chat_turn_timestamp(row.finished_at),
    }


def _chat_turn_message_exists(session: Session, row: ChatTurnRow, *, role: str) -> bool:
    return (
        session.scalar(
            select(ChatMessageRow.id).where(
                ChatMessageRow.org_id == row.org_id,
                ChatMessageRow.run_id == row.run_id,
                ChatMessageRow.role == role,
                ChatMessageRow.payload["turn_id"].as_string() == row.turn_id,
            )
        )
        is not None
    )


def _persist_chat_turn_terminal_receipt(session: Session, row: ChatTurnRow) -> None:
    """Close accepted failed/cancelled turns in the durable chat timeline.

    A worker may die after publishing user and tool rows but before an assistant
    row.  The neutral receipt keeps those rows grouped after a remount.  A
    pre-start cancellation tombstone has no user row and intentionally creates
    no orphan assistant message.
    """
    if row.status not in {"failed", "cancelled"}:
        return
    if not _chat_turn_message_exists(session, row, role="user"):
        return
    if _chat_turn_message_exists(session, row, role="assistant"):
        return
    user_language = session.scalar(select(User.language).where(User.id == row.user_id))
    if row.status == "cancelled" and user_language == "de":
        content = "Diese Antwort wurde gestoppt. Abgeschlossene Recherche-Schritte bleiben oben verfügbar."
    elif row.status == "cancelled":
        content = "This answer was stopped. Completed research steps remain available above."
    elif user_language == "de":
        content = "Diese Antwort wurde unterbrochen, bevor sie fertiggestellt werden konnte. Abgeschlossene Recherche-Schritte bleiben oben verfügbar."
    else:
        content = "This answer was interrupted before it could finish. Completed research steps remain available above."
    session.add(
        ChatMessageRow(
            org_id=row.org_id,
            run_id=row.run_id,
            role="assistant",
            content=content,
            citations=[],
            payload={
                "turn_id": row.turn_id,
                "kind": "turn_receipt",
                "status": row.status,
            },
        )
    )


def _heartbeat_chat_turn(turn_row_id: int) -> bool:
    """Refresh a live worker lease in a transaction independent of its work."""
    with db_session() as session:
        updated = session.execute(
            update(ChatTurnRow)
            .where(
                ChatTurnRow.id == turn_row_id,
                ChatTurnRow.status.in_(("running", "cancel_requested")),
            )
            .values(updated_at=datetime.now(UTC))
            .returning(ChatTurnRow.id)
        ).scalar_one_or_none()
    return updated is not None


def _expire_stale_chat_turn(session: Session, row: ChatTurnRow) -> bool:
    """Release an active slot only after its independent worker lease expires."""
    if row.status not in {"queued", "running", "cancel_requested"}:
        return False
    heartbeat = row.updated_at or row.started_at or row.created_at
    if heartbeat.tzinfo is None:
        heartbeat = heartbeat.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    if now - heartbeat <= _CHAT_TURN_STALE_AFTER:
        return False
    row.status = "cancelled" if row.status == "cancel_requested" else "failed"
    row.active_slot = None
    row.finished_at = now
    if row.status == "failed":
        row.error_message = (
            "The previous answer worker stopped reporting progress. Start a new turn to continue."
        )
    finish_ai_action(session, row.action_id, status="expired")
    _persist_chat_turn_terminal_receipt(session, row)
    ensure_chat_turn_terminal_event(session, row)
    return True


def _finish_chat_turn(
    turn_row_id: int,
    *,
    status: str,
    answer: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> str:
    """Persist one terminal turn result without overwriting a concurrent stop."""
    resolved_status = "failed"
    receipt_needed = False
    with db_session() as session:
        row = session.scalar(
            select(ChatTurnRow).where(ChatTurnRow.id == turn_row_id).with_for_update()
        )
        if row is None:
            return "failed"
        if row.status in _CHAT_TURN_TERMINAL:
            resolved_status = row.status
        else:
            resolved_status = "cancelled" if row.status == "cancel_requested" else status
            row.status = resolved_status
            row.active_slot = None
            row.finished_at = datetime.now(UTC)
            if resolved_status == "completed":
                row.answer = answer
                row.error_message = None
            elif resolved_status == "failed":
                row.error_message = error_message
        finish_ai_action(session, row.action_id, status=resolved_status)
        receipt_needed = resolved_status in {"cancelled", "failed"}
        if receipt_needed:
            _persist_chat_turn_terminal_receipt(session, row)
        ensure_chat_turn_terminal_event(session, row)
    return resolved_status


def _ensure_chat_turn_terminal_receipt(turn_row_id: int) -> None:
    with _CHAT_TURN_RECEIPT_LOCK, db_session() as session:
        row = session.scalar(
            select(ChatTurnRow).where(ChatTurnRow.id == turn_row_id).with_for_update()
        )
        if row is not None:
            _persist_chat_turn_terminal_receipt(session, row)


def _single_chat_turn_sse(row_id: int, turn_id: str) -> StreamingResponse:
    """Replay a terminal turn without starting another provider action."""

    def stream() -> Iterator[str]:
        yield ": connected\n\n"
        with db_session() as session:
            row = session.scalar(
                select(ChatTurnRow).where(ChatTurnRow.id == row_id).with_for_update()
            )
            if row is None:
                return
            body = ensure_chat_turn_terminal_event(session, row)
        if body is not None:
            yield _chat_turn_sse_frame(body)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            "X-Chat-Turn-ID": turn_id,
        },
    )


def _chat_turn_sse_frame(payload: Mapping[str, Any]) -> str:
    """Serialize one ledger row identically for original and replay streams."""
    sequence = max(0, int(payload.get("id") or 0))
    event = str(payload.get("event") or "activity")
    serialized = json.dumps(dict(payload), ensure_ascii=False, default=str)
    return f"id: {sequence}\nevent: {event}\ndata: {serialized}\n\n"


def _chat_turn_follow_response(
    *, row_id: int, turn_id: str, last_event_id: int
) -> StreamingResponse:
    """Replay and follow the append-only ledger without controlling its worker."""

    def stream() -> Iterator[str]:
        yield ": connected\n\n"
        with db_session() as session:
            row = session.get(ChatTurnRow, row_id)
            current_event_count = int(row.event_count or 0) if row is not None else 0
        cursor = last_event_id if 0 <= last_event_id <= current_event_count else 0
        last_heartbeat = time.monotonic()
        last_stale_probe = 0.0
        while True:
            with db_session() as session:
                now = time.monotonic()
                if now - last_stale_probe >= _CHAT_TURN_STALE_PROBE_SECONDS:
                    row = session.scalar(
                        select(ChatTurnRow)
                        .where(ChatTurnRow.id == row_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if row is not None:
                        _expire_stale_chat_turn(session, row)
                    last_stale_probe = now
                else:
                    row = session.get(ChatTurnRow, row_id)
                if row is None:
                    return
                status = row.status
                if status in _CHAT_TURN_TERMINAL:
                    _persist_chat_turn_terminal_receipt(session, row)
                    ensure_chat_turn_terminal_event(session, row)
                    session.flush()
                events = chat_turn_events_after(
                    session,
                    row_id,
                    org_id=row.org_id,
                    run_id=row.run_id,
                    sequence=cursor,
                )
                terminal_event = (
                    chat_turn_event_for_name(session, row_id, f"turn.{status}")
                    if status in _CHAT_TURN_TERMINAL
                    else None
                )
            for event in events:
                cursor = max(cursor, int(event.get("id") or 0))
                yield _chat_turn_sse_frame(event)
            if (
                status in _CHAT_TURN_TERMINAL
                and terminal_event is not None
                and (terminal_event.sequence <= cursor)
            ):
                return
            now = time.monotonic()
            if not events and now - last_heartbeat >= 10.0:
                last_heartbeat = now
                yield ": heartbeat\n\n"
            if not events:
                time.sleep(0.2)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            "X-Chat-Turn-ID": turn_id,
        },
    )


def _require_public_chat_web_search_scope(
    question: str,
    confirmed: bool,
    query: str | None = None,
    *,
    require_topic: bool = True,
) -> None:
    """Fail before charging when this chat turn could expose Sonar.

    The intent helper excludes exact URLs, which stay on the separately
    constrained webpage-reader path. Runtime availability is included so a
    disabled provider does not ask users to attest to processing that cannot
    occur.
    """
    explicit = explicit_web_research_request(question)
    if query is not None and (not explicit or not confirmed):
        raise HTTPException(
            422,
            {
                "code": "web_search_public_scope_confirmation_required",
                "message": "Confirm the public search terms for this web-search request.",
            },
        )
    if get_settings().websearch_enabled and explicit:
        _require_public_web_search_scope(True, confirmed)
        if require_topic and query is None and web_search_topic_required(question):
            raise HTTPException(
                422,
                {
                    "code": "web_search_topic_required",
                    "message": "Name the public topic you want to search for.",
                },
            )


class ChatTablePatch(BaseModel):
    """A user edit to a structured table persisted in the chat audit trail."""

    title: str = Field(min_length=1, max_length=240)
    columns: list[str] = Field(min_length=1, max_length=40)
    rows: list[list[str]] = Field(default_factory=list, max_length=500)


class ConversationReviewCreate(BaseModel):
    """Explicit consent and optional context for a local conversation review."""

    category: Literal["incorrect_answer", "missing_source", "tool_failure", "unsafe", "other"] = (
        "incorrect_answer"
    )
    note: str = Field(default="", max_length=4000)
    consent: bool = False


def chat(
    run_id: str, body: ChatRequest, ctx: AuthContext = Depends(require_auth)
) -> dict[str, Any]:
    _require_public_chat_web_search_scope(
        body.question, body.web_search_public_data_confirmed, body.web_search_query
    )
    with db_session() as session:
        run = _owned_run(session, run_id, ctx)
        chat_model = _resolve_run_chat_model_for(session, ctx, run, body.model)
        run.config = {**(run.config or {}), "chat_model": chat_model.id}
        org = session.get(Org, ctx.org_id)
        assert org is not None
        try:
            check_feature(org, "chat")
            if get_settings().websearch_enabled and explicit_web_research_request(body.question):
                check_capability(org, Capability.DEEP_REVIEW)
            plan = check_can_ask(
                session,
                org,
                multiplier=chat_model.multiplier,
                input_chars=len(body.question),
                context_size=body.context_size,
            )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        charge_credits(
            session,
            org,
            action="question",
            credits=question_cost(
                chat_model.multiplier,
                plan=plan,
                input_chars=len(body.question),
                context_size=body.context_size,
            ),
            run_id=run.id,
            model=chat_model.id,
        )
        selection: dict[str, Any] | None = None
        if body.selection is not None:
            doc = _owned_document(session, body.selection.document_id, ctx)
            work = session.get(WorkRow, doc.work_id)
            selection = {
                "document_id": doc.id,
                "work_id": doc.work_id,
                "title": work.title if work else "the paper",
                "page": body.selection.page,
                "quote": body.selection.quote,
                "checksum": doc.checksum,
            }
        try:
            with (
                _scoped_action_pool(
                    session,
                    org,
                    action="run_chat",
                    resource_type="run",
                    resource_id=run.id,
                    model_id=chat_model.id,
                    run_id=run.id,
                ) as pool,
                chat_turn_scope(body.turn_id),
            ):
                answer = answer_question(
                    session,
                    run,
                    pool,
                    body.question,
                    context_size=body.context_size,
                    selection=selection,
                    response_language=ctx.language,
                    assistant_preferences=ctx.assistant_preferences,
                    viewer_user_id=ctx.user_id,
                    web_search_public_data_confirmed=body.web_search_public_data_confirmed,
                    web_search_query=body.web_search_query,
                    web_search_notice_version=body.web_search_notice_version,
                )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        except LLMConfigError as exc:
            raise HTTPException(
                503,
                ai_unavailable_message(),
            ) from exc
        except ChatError as exc:
            raise HTTPException(422, str(exc)) from exc
        charge_credits(
            session,
            org,
            action="agent_tools",
            credits=agent_tool_cost(answer.tools_used, chat_model.multiplier, plan=plan)
            + question_settlement_cost(
                chat_model.multiplier,
                plan=plan,
                input_chars=len(body.question),
                requested_context_size=body.context_size,
                sources_considered=answer.sources_considered,
                output_chars=len(answer.answer),
            ),
            run_id=run.id,
            model=chat_model.id,
        )
        return answer.model_dump()


def active_chat_turn(
    run_id: str, ctx: AuthContext = Depends(require_auth)
) -> dict[str, Any] | None:
    """Discover this user's active turn without exposing its request body."""
    with db_session() as session:
        run = _owned_run(session, run_id, ctx)
        row = session.scalar(
            select(ChatTurnRow)
            .where(
                ChatTurnRow.run_id == run.id,
                ChatTurnRow.org_id == ctx.org_id,
                ChatTurnRow.user_id == ctx.user_id,
                ChatTurnRow.active_slot == 1,
            )
            .order_by(ChatTurnRow.id.desc())
            .with_for_update()
        )
        if row is None:
            return None
        _expire_stale_chat_turn(session, row)
        state = _chat_turn_state(row)
        row_id = row.id
        terminal = row.status in _CHAT_TURN_TERMINAL
    if terminal:
        _ensure_chat_turn_terminal_receipt(row_id)
    return state


def latest_chat_turn(
    run_id: str, ctx: AuthContext = Depends(require_auth)
) -> dict[str, Any] | None:
    """Return this user's newest receipt, including terminal reconnects."""
    with db_session() as session:
        run = _owned_run(session, run_id, ctx)
        row = session.scalar(
            select(ChatTurnRow)
            .where(
                ChatTurnRow.run_id == run.id,
                ChatTurnRow.org_id == ctx.org_id,
                ChatTurnRow.user_id == ctx.user_id,
            )
            .order_by(ChatTurnRow.id.desc())
            .limit(1)
            .with_for_update()
        )
        if row is None:
            return None
        _expire_stale_chat_turn(session, row)
        state = _chat_turn_state(row)
        row_id = row.id
        terminal = row.status in _CHAT_TURN_TERMINAL
    if terminal:
        _ensure_chat_turn_terminal_receipt(row_id)
    return state


def chat_turn_status(
    run_id: str, turn_id: str, ctx: AuthContext = Depends(require_auth)
) -> dict[str, Any]:
    """Read one owner-scoped turn status without its prompt or request hash."""
    with db_session() as session:
        run = _owned_run(session, run_id, ctx)
        row = session.scalar(
            select(ChatTurnRow)
            .where(
                ChatTurnRow.run_id == run.id,
                ChatTurnRow.org_id == ctx.org_id,
                ChatTurnRow.user_id == ctx.user_id,
                ChatTurnRow.turn_id == turn_id,
            )
            .with_for_update()
        )
        if row is None:
            raise HTTPException(404, "chat turn not found")
        _expire_stale_chat_turn(session, row)
        state = _chat_turn_state(row)
        row_id = row.id
        terminal = row.status in _CHAT_TURN_TERMINAL
    if terminal:
        _ensure_chat_turn_terminal_receipt(row_id)
    return state


def follow_chat_turn(
    run_id: str,
    turn_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_auth),
) -> StreamingResponse:
    """Bodyless reconnect channel over durable ChatTurnRow state."""
    with db_session() as session:
        run = _owned_run(session, run_id, ctx)
        row = session.scalar(
            select(ChatTurnRow).where(
                ChatTurnRow.run_id == run.id,
                ChatTurnRow.org_id == ctx.org_id,
                ChatTurnRow.user_id == ctx.user_id,
                ChatTurnRow.turn_id == turn_id,
            )
        )
        if row is None:
            raise HTTPException(404, "chat turn not found")
        row_id = row.id
    return _chat_turn_follow_response(
        row_id=row_id, turn_id=turn_id, last_event_id=_last_sse_event_id(request)
    )


def stop_chat_turn(
    run_id: str, turn_id: str, ctx: AuthContext = Depends(require_auth)
) -> dict[str, Any]:
    """Request cancellation, including before the matching stream starts."""
    if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{7,63}", turn_id):
        raise HTTPException(422, "invalid turn id")
    now = datetime.now(UTC)
    with db_session() as session:
        run = _owned_run(session, run_id, ctx)
        _signal_chat_turn_cancel(ctx.org_id, run.id, turn_id)
        session.scalar(select(Run.id).where(Run.id == run.id).with_for_update())
        turn = session.scalar(
            select(ChatTurnRow).where(
                ChatTurnRow.run_id == run.id,
                ChatTurnRow.turn_id == turn_id,
                ChatTurnRow.org_id == ctx.org_id,
            )
        )
        if turn is not None and turn.user_id != ctx.user_id:
            raise HTTPException(404, "chat turn not found")
        if turn is None:
            turn = ChatTurnRow(
                turn_id=turn_id,
                org_id=ctx.org_id,
                run_id=run.id,
                user_id=ctx.user_id,
                action_id=_chat_turn_action_id(ctx.org_id, run.id, turn_id),
                status="cancelled",
                active_slot=None,
                cancel_requested_at=now,
                finished_at=now,
            )
            session.add(turn)
            resolved_status = "cancelled"
        elif turn.status == "queued":
            updated_status = session.execute(
                update(ChatTurnRow)
                .where(ChatTurnRow.id == turn.id, ChatTurnRow.status == "queued")
                .values(
                    status="cancelled",
                    active_slot=None,
                    cancel_requested_at=turn.cancel_requested_at or now,
                    finished_at=now,
                )
                .returning(ChatTurnRow.status)
            ).scalar_one_or_none()
            session.expire_all()
            resolved_status = (
                str(updated_status)
                if updated_status is not None
                else str(
                    session.scalar(select(ChatTurnRow.status).where(ChatTurnRow.id == turn.id))
                )
            )
        elif turn.status == "running":
            updated_status = session.execute(
                update(ChatTurnRow)
                .where(ChatTurnRow.id == turn.id, ChatTurnRow.status == "running")
                .values(
                    status="cancel_requested",
                    cancel_requested_at=turn.cancel_requested_at or now,
                )
                .returning(ChatTurnRow.status)
            ).scalar_one_or_none()
            session.expire_all()
            resolved_status = (
                str(updated_status)
                if updated_status is not None
                else str(
                    session.scalar(select(ChatTurnRow.status).where(ChatTurnRow.id == turn.id))
                )
            )
        else:
            resolved_status = turn.status
        session.flush()
        turn_row_id = turn.id
        if resolved_status in _CHAT_TURN_TERMINAL:
            terminal_turn = session.scalar(
                select(ChatTurnRow)
                .where(ChatTurnRow.id == turn_row_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if terminal_turn is not None:
                _persist_chat_turn_terminal_receipt(session, terminal_turn)
                ensure_chat_turn_terminal_event(session, terminal_turn)
    if resolved_status in _CHAT_TURN_TERMINAL:
        _ensure_chat_turn_terminal_receipt(turn_row_id)
    return {"turn_id": turn_id, "status": resolved_status}


def stream_chat(
    run_id: str, body: ChatRequest, ctx: AuthContext = Depends(require_auth)
) -> StreamingResponse:
    """Stream one durable, cancellable and idempotent grounded chat turn."""
    _require_public_chat_web_search_scope(
        body.question,
        body.web_search_public_data_confirmed,
        body.web_search_query,
        require_topic=False,
    )
    replay: tuple[str, dict[str, Any]] | None = None
    chat_model: ChatModel | None = None
    selection: dict[str, Any] | None = None
    try:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            resolved_run_id = run.id
            session.scalar(select(Run.id).where(Run.id == run.id).with_for_update())
            turn = session.scalar(
                select(ChatTurnRow).where(
                    ChatTurnRow.run_id == run.id,
                    ChatTurnRow.turn_id == body.turn_id,
                    ChatTurnRow.org_id == ctx.org_id,
                )
            )
            if turn is not None:
                if turn.user_id != ctx.user_id:
                    raise HTTPException(404, "chat turn not found")
                replay_model_id = turn.model
                if body.model is not None:
                    replay_model_id = _resolve_chat_model_for(session, ctx, body.model).id
                replay_hash = _chat_turn_request_hash(
                    body.model_dump(mode="json", exclude={"turn_id", "model"}),
                    replay_model_id,
                )
                if turn.request_hash and turn.request_hash != replay_hash:
                    raise HTTPException(409, "turn id is already bound to another request")
                if _chat_turn_is_cancelled(turn.status):
                    replay = ("turn.cancelled", {"status": "cancelled"})
                elif turn.status == "completed":
                    replay = ("turn.completed", {"answer": turn.answer or {}})
                elif turn.status == "failed":
                    replay = (
                        "turn.failed",
                        {"message": turn.error_message or "This turn could not be completed."},
                    )
                else:
                    raise HTTPException(
                        409,
                        {
                            "message": "this turn is already running",
                            "turn_id": turn.turn_id,
                        },
                    )
            else:
                _require_public_chat_web_search_scope(
                    body.question,
                    body.web_search_public_data_confirmed,
                    body.web_search_query,
                )
                chat_model = _resolve_run_chat_model_for(session, ctx, run, body.model)
                run.config = {**(run.config or {}), "chat_model": chat_model.id}
                org = session.get(Org, ctx.org_id)
                assert org is not None
                try:
                    check_feature(org, "chat")
                    if get_settings().websearch_enabled and explicit_web_research_request(
                        body.question
                    ):
                        check_capability(org, Capability.DEEP_REVIEW)
                    check_can_ask(
                        session,
                        org,
                        multiplier=chat_model.multiplier,
                        input_chars=len(body.question),
                        context_size=body.context_size,
                    )
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
                if body.selection is not None:
                    doc = _owned_document(session, body.selection.document_id, ctx)
                    work = session.get(WorkRow, doc.work_id)
                    selection = {
                        "document_id": doc.id,
                        "work_id": doc.work_id,
                        "title": work.title if work else "the paper",
                        "page": body.selection.page,
                        "quote": body.selection.quote,
                        "checksum": doc.checksum,
                    }
                request_hash = _chat_turn_request_hash(
                    body.model_dump(mode="json", exclude={"turn_id", "model"}),
                    chat_model.id,
                )
                active = session.scalar(
                    select(ChatTurnRow)
                    .where(ChatTurnRow.run_id == run.id, ChatTurnRow.active_slot == 1)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if active is not None and _expire_stale_chat_turn(session, active):
                    _persist_chat_turn_terminal_receipt(session, active)
                    active = None
                if active is not None:
                    detail: dict[str, Any] = {"message": "another turn is already running"}
                    if active.user_id == ctx.user_id:
                        detail["turn_id"] = active.turn_id
                    raise HTTPException(409, detail)
                turn = ChatTurnRow(
                    turn_id=body.turn_id,
                    org_id=ctx.org_id,
                    run_id=run.id,
                    user_id=ctx.user_id,
                    question=body.question,
                    request_hash=request_hash,
                    model=chat_model.id,
                    status="queued",
                    active_slot=1,
                    action_id=_chat_turn_action_id(ctx.org_id, run.id, body.turn_id),
                )
                session.add(turn)
                session.flush()
            turn_row_id = turn.id
    except IntegrityError as exc:
        raise HTTPException(409, "this chat turn already exists") from exc
    if replay is not None:
        return _single_chat_turn_sse(turn_row_id, body.turn_id)
    assert chat_model is not None
    buffered_delta = ""
    buffered_reasoning = ""
    deferred_answer_completed: dict[str, Any] | None = None
    streamed_answer = ""
    cancel_event = _chat_turn_cancel_event(ctx.org_id, resolved_run_id, body.turn_id)
    cancel_probe_lock = threading.Lock()
    last_cancel_probe = 0.0

    def cancelled() -> bool:
        nonlocal last_cancel_probe
        if cancel_event.is_set():
            return True
        now = time.monotonic()
        with cancel_probe_lock:
            if cancel_event.is_set():
                return True
            if now - last_cancel_probe < 0.15:
                return False
            last_cancel_probe = now
            with db_session() as probe_session:
                status = probe_session.scalar(
                    select(ChatTurnRow.status).where(ChatTurnRow.id == turn_row_id)
                )
            if status is None or status not in {"queued", "running"}:
                cancel_event.set()
                return True
        return False

    def raise_if_cancelled() -> None:
        if cancelled():
            raise LLMCancelledError("chat turn cancelled")

    def emit(event: str, payload: dict[str, Any], *, event_session: Session | None = None) -> None:
        if event_session is not None:
            append_chat_turn_event(event_session, turn_row_id, event=event, payload=payload)
            return
        with db_session() as durable_session:
            append_chat_turn_event(durable_session, turn_row_id, event=event, payload=payload)

    def flush_delta(event_session: Session | None = None) -> None:
        nonlocal buffered_delta
        if buffered_delta:
            emit(
                "answer.delta",
                {"delta": buffered_delta},
                event_session=event_session,
            )
            buffered_delta = ""

    def flush_reasoning(event_session: Session | None = None) -> None:
        nonlocal buffered_reasoning
        if buffered_reasoning:
            emit(
                "reasoning.delta",
                {"reasoning": buffered_reasoning},
                event_session=event_session,
            )
            buffered_reasoning = ""

    def on_delta(delta: str) -> None:
        nonlocal buffered_delta, streamed_answer
        raise_if_cancelled()
        flush_reasoning()
        streamed_answer += delta
        buffered_delta += delta
        if len(buffered_delta) >= 28 or "\n" in buffered_delta:
            flush_delta()

    def on_reasoning(delta: str) -> None:
        nonlocal buffered_reasoning
        raise_if_cancelled()
        buffered_reasoning += delta
        if len(buffered_reasoning) >= 28 or "\n" in buffered_reasoning:
            flush_reasoning()

    def on_stream_reset() -> None:
        nonlocal buffered_delta, buffered_reasoning, streamed_answer
        raise_if_cancelled()
        buffered_delta = ""
        buffered_reasoning = ""
        streamed_answer = ""
        emit(
            "answer.reset",
            {
                "phase": "writing",
                "label": "Continuing with a stable research route",
            },
        )

    def on_event(event: str, payload: dict[str, Any]) -> None:
        nonlocal deferred_answer_completed
        raise_if_cancelled()
        if event == "answer.completed":
            deferred_answer_completed = dict(payload)
            return
        emit(event, payload)

    def persist_cancelled_partial() -> None:
        """Keep already visible prose stable after a stop and page reload."""
        content = streamed_answer.strip()
        if not content:
            return
        with db_session() as partial_session:
            existing = partial_session.scalar(
                select(ChatMessageRow).where(
                    ChatMessageRow.run_id == resolved_run_id,
                    ChatMessageRow.org_id == ctx.org_id,
                    ChatMessageRow.role == "assistant",
                    ChatMessageRow.payload["turn_id"].as_string() == body.turn_id,
                )
            )
            partial_payload = {
                "turn_id": body.turn_id,
                "cancelled": True,
                "partial": True,
            }
            if existing is not None:
                existing.content = content
                existing.payload = {**(existing.payload or {}), **partial_payload}
            else:
                partial_session.add(
                    ChatMessageRow(
                        org_id=ctx.org_id,
                        run_id=resolved_run_id,
                        role="assistant",
                        content=content,
                        citations=[],
                        payload=partial_payload,
                    )
                )
            turn = partial_session.get(ChatTurnRow, turn_row_id)
            if turn is not None and turn.status in {
                "cancel_requested",
                "cancelled",
            }:
                turn.answer = {
                    "answer": content,
                    "cancelled": True,
                    "partial": True,
                }

    def maintain_worker_lease(stop: threading.Event) -> None:
        while not stop.wait(_CHAT_TURN_HEARTBEAT_SECONDS):
            try:
                live = _heartbeat_chat_turn(turn_row_id)
            except Exception:
                logging.getLogger(__name__).warning(
                    "chat turn heartbeat failed",
                    extra={"run_id": resolved_run_id, "turn_id": body.turn_id},
                    exc_info=True,
                )
                continue
            if not live:
                return

    def produce() -> None:
        heartbeat_stop = threading.Event()
        heartbeat_thread = threading.Thread(
            target=maintain_worker_lease,
            args=(heartbeat_stop,),
            daemon=True,
            name=f"chat-heartbeat-{resolved_run_id}-{body.turn_id[:8]}",
        )
        heartbeat_thread.start()
        try:
            with db_session() as session:
                turn = session.scalar(
                    select(ChatTurnRow).where(ChatTurnRow.id == turn_row_id).with_for_update()
                )
                if turn is None or _chat_turn_is_cancelled(turn.status):
                    raise LLMCancelledError("chat turn cancelled before start")
                if turn.status != "queued":
                    raise RuntimeError("chat turn was already claimed")
                turn.status = "running"
                turn.started_at = datetime.now(UTC)
                turn.updated_at = turn.started_at
                append_chat_turn_event_for_row(
                    session,
                    turn,
                    event="turn.started",
                    payload={"status": "running"},
                )
                session.commit()
                run = session.get(Run, resolved_run_id)
                org = session.get(Org, ctx.org_id)
                if run is None or run.org_id != ctx.org_id or org is None:
                    raise RuntimeError("conversation is no longer available")
                raise_if_cancelled()
                plan = check_can_ask(
                    session,
                    org,
                    multiplier=chat_model.multiplier,
                    input_chars=len(body.question),
                    context_size=body.context_size,
                )
                turn = session.get(ChatTurnRow, turn_row_id)
                assert turn is not None
                if not turn.base_charged:
                    raise_if_cancelled()
                    charge_credits(
                        session,
                        org,
                        action="question",
                        credits=question_cost(
                            chat_model.multiplier,
                            plan=plan,
                            input_chars=len(body.question),
                            context_size=body.context_size,
                        ),
                        run_id=run.id,
                        model=chat_model.id,
                    )
                    turn.base_charged = True
                    session.commit()
                with _scoped_action_pool(
                    session,
                    org,
                    action="run_chat",
                    resource_type="chat_turn",
                    resource_id=body.turn_id,
                    model_id=chat_model.id,
                    run_id=run.id,
                    action_id=turn.action_id,
                ) as pool:
                    pool.cancel_check = cancelled
                    with chat_turn_scope(body.turn_id):
                        answer = answer_question(
                            session,
                            run,
                            pool,
                            body.question,
                            context_size=body.context_size,
                            selection=selection,
                            response_language=ctx.language,
                            assistant_preferences=ctx.assistant_preferences,
                            viewer_user_id=ctx.user_id,
                            event_sink=on_event,
                            delta_sink=on_delta,
                            reasoning_sink=on_reasoning if chat_model.reasoning_visible else None,
                            stream_reset_sink=on_stream_reset,
                            web_search_public_data_confirmed=body.web_search_public_data_confirmed,
                            web_search_query=body.web_search_query,
                            web_search_notice_version=body.web_search_notice_version,
                        )
                raise_if_cancelled()
                flush_delta(session)
                flush_reasoning(session)
                if deferred_answer_completed is not None:
                    emit(
                        "answer.completed",
                        deferred_answer_completed,
                        event_session=session,
                    )
                turn = session.scalar(
                    select(ChatTurnRow)
                    .where(ChatTurnRow.id == turn_row_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                assert turn is not None
                if turn.status != "running":
                    raise LLMCancelledError("chat turn lease is no longer active")
                if not turn.settlement_charged:
                    charge_credits(
                        session,
                        org,
                        action="agent_tools",
                        credits=agent_tool_cost(answer.tools_used, chat_model.multiplier, plan=plan)
                        + question_settlement_cost(
                            chat_model.multiplier,
                            plan=plan,
                            input_chars=len(body.question),
                            requested_context_size=body.context_size,
                            sources_considered=answer.sources_considered,
                            output_chars=len(answer.answer),
                        ),
                        run_id=run.id,
                        model=chat_model.id,
                    )
                    turn.settlement_charged = True
                answer_payload = answer.model_dump()
                turn.answer = answer_payload
                turn.status = "completed"
                turn.active_slot = None
                turn.finished_at = datetime.now(UTC)
                append_chat_turn_event_for_row(
                    session,
                    turn,
                    event="turn.completed",
                    payload={"answer": answer_payload},
                    trusted_payload=True,
                )
                session.commit()
        except LLMCancelledError:
            flush_delta()
            flush_reasoning()
            persist_cancelled_partial()
            status = _finish_chat_turn(turn_row_id, status="cancelled")
            if status == "cancelled":
                _ensure_chat_turn_terminal_receipt(turn_row_id)
        except EntitlementError as exc:
            message = str(exc)
            flush_delta()
            flush_reasoning()
            status = _finish_chat_turn(turn_row_id, status="failed", error_message=message)
            if status == "cancelled":
                persist_cancelled_partial()
                _ensure_chat_turn_terminal_receipt(turn_row_id)
            else:
                _ensure_chat_turn_terminal_receipt(turn_row_id)
        except (LLMConfigError, ChatError) as exc:
            logging.getLogger(__name__).warning(
                "streamed chat turn failed reason=chat_or_configuration_error run_id=%s turn_id=%s error_class=%s cause_class=%s",
                resolved_run_id,
                body.turn_id,
                type(exc).__name__,
                type(exc.__cause__).__name__ if exc.__cause__ is not None else "none",
            )
            message = "The AI assistant could not complete this turn. Please try again shortly."
            flush_delta()
            flush_reasoning()
            status = _finish_chat_turn(turn_row_id, status="failed", error_message=message)
            if status == "cancelled":
                persist_cancelled_partial()
                _ensure_chat_turn_terminal_receipt(turn_row_id)
            else:
                _ensure_chat_turn_terminal_receipt(turn_row_id)
        except Exception:
            logging.exception("streamed chat turn failed", extra={"run_id": resolved_run_id})
            message = "Something interrupted this answer. Your completed research steps are still saved; please try again."
            flush_delta()
            flush_reasoning()
            status = _finish_chat_turn(turn_row_id, status="failed", error_message=message)
            if status == "cancelled":
                persist_cancelled_partial()
                _ensure_chat_turn_terminal_receipt(turn_row_id)
            else:
                _ensure_chat_turn_terminal_receipt(turn_row_id)
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=0.25)
            _release_chat_turn_cancel_event(ctx.org_id, resolved_run_id, body.turn_id)

    worker = threading.Thread(
        target=produce,
        daemon=True,
        name=f"chat-{resolved_run_id}-{body.turn_id[:8]}",
    )
    worker.start()
    return _chat_turn_follow_response(row_id=turn_row_id, turn_id=body.turn_id, last_event_id=0)


def get_chat(run_id: str, ctx: AuthContext = Depends(require_auth)) -> list[dict[str, Any]]:
    with db_session() as session:
        run = _owned_run(session, run_id, ctx)
        return [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "citations": m.citations,
                "payload": web_citation_payload(m.payload),
                "created_at": m.created_at.isoformat(),
            }
            for m in chat_history(session, run.id, org_id=ctx.org_id)
        ]


def _editable_chat_table(
    session: Session, *, run: Run, message_id: int, ctx: AuthContext
) -> tuple[ChatMessageRow, dict[str, Any], dict[str, Any]]:
    message = session.get(ChatMessageRow, message_id)
    if (
        message is None
        or message.org_id != ctx.org_id
        or message.run_id != run.id
        or (message.role != "tool")
    ):
        raise HTTPException(404, "table not found")
    payload = dict(message.payload or {})
    table = payload.get("table")
    if not isinstance(table, dict):
        results = payload.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict):
            candidate = results[0]
            if isinstance(candidate.get("columns"), list) and isinstance(
                candidate.get("rows"), list
            ):
                table = {
                    "title": candidate.get("title") or payload.get("query") or "Research table",
                    "columns": candidate["columns"],
                    "rows": candidate["rows"],
                }
    if not isinstance(table, dict):
        raise HTTPException(404, "table not found")
    return (message, payload, table)


def _validated_chat_table(body: ChatTablePatch) -> dict[str, Any]:
    title = body.title.strip()
    columns = [str(column).strip() for column in body.columns]
    if not title:
        raise HTTPException(422, "table title cannot be empty")
    if any(not column for column in columns):
        raise HTTPException(422, "column names cannot be empty")
    if any(len(column) > 240 for column in columns):
        raise HTTPException(422, "column names are limited to 240 characters")
    rows: list[list[str]] = []
    for row in body.rows:
        if len(row) != len(columns):
            raise HTTPException(422, "every row must contain one cell per column")
        cleaned = [str(cell) for cell in row]
        if any(len(cell) > 4000 for cell in cleaned):
            raise HTTPException(422, "table cells are limited to 4,000 characters")
        rows.append(cleaned)
    return {"title": title, "columns": columns, "rows": rows}


def build_router(ctx: AppContext) -> APIRouter:
    """Register the chat routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    router.post("/runs/{run_id}/chat")(chat)

    router.get("/runs/{run_id}/chat/turns/active")(active_chat_turn)

    router.get("/runs/{run_id}/chat/turns/latest")(latest_chat_turn)

    router.get("/runs/{run_id}/chat/turns/{turn_id}")(chat_turn_status)

    router.get("/runs/{run_id}/chat/turns/{turn_id}/events/stream")(follow_chat_turn)

    router.post("/runs/{run_id}/chat/turns/{turn_id}/stop")(stop_chat_turn)

    router.post("/runs/{run_id}/chat/stream")(stream_chat)

    router.get("/runs/{run_id}/chat")(get_chat)

    @router.patch("/runs/{run_id}/chat/{message_id}/table")
    def update_chat_table(
        run_id: str,
        message_id: int,
        body: ChatTablePatch,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Persist edits to an agent-created table without rewriting prose."""
        updated = _validated_chat_table(body)
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            message, payload, current = _editable_chat_table(
                session, run=run, message_id=message_id, ctx=ctx
            )
            if "table_original" not in payload:
                payload["table_original"] = {
                    "title": str(current.get("title") or "Research table"),
                    "columns": [str(value) for value in current.get("columns") or []],
                    "rows": [
                        [str(value) for value in row]
                        for row in current.get("rows") or []
                        if isinstance(row, list)
                    ],
                }
            payload["table"] = updated
            results = list(payload.get("results") or [])
            if results and isinstance(results[0], dict):
                results[0] = {**results[0], **updated}
            else:
                results = [dict(updated)]
            payload["results"] = results
            payload["table_revision"] = int(payload.get("table_revision") or 0) + 1
            payload["table_updated_at"] = datetime.now(UTC).isoformat()
            message.payload = payload
            session.flush()
            return {
                **updated,
                "revision": payload["table_revision"],
                "original": payload["table_original"],
                "updated_at": payload["table_updated_at"],
            }

    @router.post("/runs/{run_id}/chat/{message_id}/table/reset")
    def reset_chat_table(
        run_id: str, message_id: int, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Restore the generated version while retaining a revision record."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            message, payload, current = _editable_chat_table(
                session, run=run, message_id=message_id, ctx=ctx
            )
            original = payload.get("table_original")
            if not isinstance(original, dict):
                original = {
                    "title": str(current.get("title") or "Research table"),
                    "columns": [str(value) for value in current.get("columns") or []],
                    "rows": [
                        [str(value) for value in row]
                        for row in current.get("rows") or []
                        if isinstance(row, list)
                    ],
                }
                payload["table_original"] = original
            restored = _validated_chat_table(ChatTablePatch.model_validate(original))
            payload["table"] = restored
            results = list(payload.get("results") or [])
            if results and isinstance(results[0], dict):
                results[0] = {**results[0], **restored}
            else:
                results = [dict(restored)]
            payload["results"] = results
            payload["table_revision"] = int(payload.get("table_revision") or 0) + 1
            payload["table_updated_at"] = datetime.now(UTC).isoformat()
            message.payload = payload
            session.flush()
            return {
                **restored,
                "revision": payload["table_revision"],
                "original": original,
                "updated_at": payload["table_updated_at"],
            }

    @router.post("/runs/{run_id}/chat-report", status_code=201)
    def submit_conversation_review(
        run_id: str,
        body: ConversationReviewCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Store a consented review request inside this community instance.

        The current transcript boundary is frozen, so later conversation turns
        cannot silently enter the request. This route performs no provider or
        hosted-operator egress.
        """

        if not body.consent:
            raise HTTPException(
                422,
                "consent is required before this conversation can be reviewed",
            )
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            message_through_id = int(
                session.scalar(
                    select(func.max(ChatMessageRow.id)).where(
                        ChatMessageRow.run_id == run.id,
                        ChatMessageRow.org_id == ctx.org_id,
                    )
                )
                or 0
            )
            row = session.scalar(
                select(ConversationReviewRow).where(
                    ConversationReviewRow.run_id == run.id,
                    ConversationReviewRow.user_id == ctx.user_id,
                )
            )
            if row is None:
                row = ConversationReviewRow(
                    org_id=ctx.org_id,
                    run_id=run.id,
                    user_id=ctx.user_id,
                )
                session.add(row)
            row.message_through_id = message_through_id
            row.category = body.category
            row.note = body.note.strip()
            row.consented = True
            row.status = "open"
            row.updated_at = datetime.now(UTC)
            session.flush()
            return {"id": row.public_id, "status": row.status}

    return router

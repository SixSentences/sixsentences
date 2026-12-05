"""Agent turns helpers used by several services; they become service APIs once databases separate."""

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sixsentences_server.agent.events import (
    agent_cancellation_scope,
    agent_event_sink,
    safe_event_value,
)
from sixsentences_server.agent.ledger import (
    AGENT_TURN_TERMINAL,
    AgentTurnActiveError,
    AgentTurnConflictError,
    AgentTurnLeaseLostError,
    AgentTurnOwnershipError,
    agent_events_after,
    agent_turn_cancelled,
    agent_turn_lease_scope,
    agent_turn_request_hash,
    append_agent_event,
    claim_agent_turn,
    expire_stale_agent_turn,
    finish_agent_turn,
    heartbeat_agent_turn,
    reserve_agent_turn,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core.db import (
    AgentEventRow,
    AgentTurnRow,
    CapacityReservationRow,
    DatasetMessageRow,
    InterviewMessageRow,
    InterviewRow,
    ResearchDatasetRow,
    SurveyMessageRow,
    SurveyRow,
    VoiceStudyMessageRow,
    VoiceStudyRow,
    WriterDocumentRow,
    WriterMessageRow,
    db_session,
    new_public_id,
)
from sixsentences_server.llm.base import LLMCancelledError


def _specialist_change_events(kind: str, result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Normalize validated specialist results into inspectable UI events."""
    candidates: list[Mapping[str, Any]] = []
    for key in ("actions", "proposals", "edits", "quotes"):
        if kind == "manuscript" and key == "edits":
            continue
        value = result.get(key)
        if isinstance(value, list):
            candidates.extend(
                item
                for item in value
                if isinstance(item, Mapping) and (not item.get("timeline_hidden"))
            )
    events: list[dict[str, Any]] = []
    for index, item in enumerate(candidates, start=1):
        operation = str(
            item.get("operation")
            or item.get("type")
            or ("edit_source" if kind == "manuscript" else "change")
        )
        label = str(
            item.get("label")
            or item.get("title")
            or item.get("name")
            or item.get("text")
            or operation.replace("_", " ").title()
        )[:500]
        detail = str(item.get("detail") or item.get("replace") or item.get("description") or "")[
            :2000
        ]
        applied = item.get("applied") is True
        events.append(
            {
                "event": "change.completed" if applied else "change.proposed",
                "tool": f"{kind}.apply_change",
                "operation": operation,
                "label": label,
                "detail": detail,
                "input": safe_event_value(
                    item.get("input")
                    if item.get("input") is not None
                    else {
                        key: value
                        for key, value in item.items()
                        if key
                        not in {
                            "result",
                            "output",
                            "before",
                            "after",
                            "timeline_hidden",
                        }
                    }
                ),
                "output": safe_event_value(item.get("result") or item.get("output")),
                "before": safe_event_value(
                    item.get("before") if "before" in item else item.get("find")
                ),
                "after": safe_event_value(
                    item.get("after")
                    if "after" in item
                    else item.get("replace") or item.get("changes")
                ),
                "applied": applied,
                "index": index,
                "total": len(candidates),
            }
        )
    return events


_SPECIALIST_ARTIFACT_KINDS = frozenset(
    {"pdf", "table", "visual", "dataset", "manuscript", "file", "document", "audio"}
)


_SPECIALIST_ARTIFACT_APP_PREFIXES = (
    "/figures",
    "/data/",
    "/writer/",
    "/interviews/",
    "/surveys/",
    "/projects/",
)


_SPECIALIST_RESOURCE_MESSAGES: dict[str, tuple[type[Any], type[Any], str]] = {
    "manuscript": (WriterDocumentRow, WriterMessageRow, "document_id"),
    "dataset": (ResearchDatasetRow, DatasetMessageRow, "dataset_id"),
    "interview": (InterviewRow, InterviewMessageRow, "interview_id"),
    "interview-study": (VoiceStudyRow, VoiceStudyMessageRow, "study_id"),
    "survey": (SurveyRow, SurveyMessageRow, "survey_id"),
}


_SPECIALIST_CAPACITY_SCOPE: dict[str, tuple[str, tuple[str, str]]] = {
    "manuscript": ("writer", ("writer_chat", "writer_chat_result_review")),
    "dataset": ("dataset", ("dataset_chat", "dataset_chat_result_review")),
    "interview": ("interview", ("interview_chat", "interview_chat_result_review")),
    "interview-study": (
        "voice_study",
        ("voice_study_chat", "voice_study_chat_result_review"),
    ),
    "survey": ("survey", ("survey_chat", "survey_chat_result_review")),
}


_SPECIALIST_TERMINAL_RECEIPT_CONTENT = {
    "cancelled": "This agent task was stopped.",
    "failed": "This agent task could not be completed.",
}


_SPECIALIST_TERMINAL_RECEIPT_KEY = "agent_terminal_receipt"


_CREATOR_PRIVATE_AGENT_TURN_KINDS = frozenset({"repository-prose", "repository-proposal"})


def _specialist_resource_row(
    session: Session, resource_model: type[Any], *, resource_id: str, org_id: int
) -> Any | None:
    resource = session.scalar(
        select(resource_model).where(
            resource_model.public_id == resource_id, resource_model.org_id == org_id
        )
    )
    if resource is None and resource_id.isdigit():
        candidate = session.get(resource_model, int(resource_id))
        if candidate is not None and candidate.org_id == org_id:
            resource = candidate
    return resource


def _begin_specialist_chat_start(session: Session) -> None:
    """Serialize a synchronous chat start with reset on SQLite."""
    if session.get_bind().dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")


def _lock_specialist_chat_resource(session: Session, resource: Any) -> None:
    """Hold the resource until the active capacity guard is committed."""
    resource_model: Any = type(resource)
    locked = session.scalar(
        select(resource_model).where(resource_model.id == resource.id).with_for_update()
    )
    if locked is None:
        raise HTTPException(404, "specialist chat not found")


def _reset_specialist_chat(
    session: Session, *, kind: str, resource_id: str, resource: Any, org_id: int
) -> dict[str, Any]:
    """Atomically remove one specialist conversation without domain data.

    The resource row is the shared serialization point with new specialist
    reservations. Active workers are never deleted; callers must stop or wait
    for the turn to reach a terminal state before retrying the reset.
    """
    mapping = _SPECIALIST_RESOURCE_MESSAGES.get(kind)
    if mapping is None:
        raise HTTPException(404, "specialist chat not found")
    resource_model, message_model, foreign_key = mapping
    locked_resource = session.scalar(
        select(resource_model)
        .where(resource_model.id == resource.id, resource_model.org_id == org_id)
        .with_for_update()
    )
    if locked_resource is None:
        raise HTTPException(404, "specialist chat not found")
    resource_aliases = {
        resource_id,
        str(resource.id),
        str(getattr(resource, "public_id", "")),
    }
    resource_aliases.discard("")
    active = session.scalar(
        select(AgentTurnRow)
        .where(
            AgentTurnRow.org_id == org_id,
            AgentTurnRow.resource_kind == kind,
            AgentTurnRow.resource_id.in_(resource_aliases),
            AgentTurnRow.active_slot == 1,
        )
        .with_for_update()
    )
    if active is not None:
        _reap_stale_agent_turn(session, active.id)
        session.refresh(active)
        if active.active_slot == 1:
            raise HTTPException(
                409,
                "an agent turn is still running; stop it or wait before clearing the chat",
            )
    capacity_scope = _SPECIALIST_CAPACITY_SCOPE[kind]
    active_action = session.scalar(
        select(CapacityReservationRow)
        .where(
            CapacityReservationRow.org_id == org_id,
            CapacityReservationRow.resource_type == capacity_scope[0],
            CapacityReservationRow.resource_id == str(resource.id),
            CapacityReservationRow.action.in_(capacity_scope[1]),
            CapacityReservationRow.status == "active",
        )
        .with_for_update()
    )
    if active_action is not None:
        raise HTTPException(
            409,
            "an agent turn is still running; stop it or wait before clearing the chat",
        )
    turn_ids = select(AgentTurnRow.id).where(
        AgentTurnRow.org_id == org_id,
        AgentTurnRow.resource_kind == kind,
        AgentTurnRow.resource_id.in_(resource_aliases),
    )
    message_count = int(
        session.scalar(
            select(func.count(message_model.id)).where(
                getattr(message_model, foreign_key) == resource.id,
                message_model.org_id == org_id,
            )
        )
        or 0
    )
    turn_count = int(
        session.scalar(select(func.count(AgentTurnRow.id)).where(AgentTurnRow.id.in_(turn_ids)))
        or 0
    )
    session.execute(delete(AgentEventRow).where(AgentEventRow.turn_id.in_(turn_ids)))
    session.execute(delete(AgentTurnRow).where(AgentTurnRow.id.in_(turn_ids)))
    session.execute(
        delete(message_model).where(
            getattr(message_model, foreign_key) == resource.id,
            message_model.org_id == org_id,
        )
    )
    return {"ok": True, "messages_deleted": message_count, "turns_deleted": turn_count}


def _specialist_message_belongs_to_turn(message: Any, turn_id: str) -> bool:
    """Return whether a durable chat row belongs to the current agent turn."""
    payload = message.payload if isinstance(message.payload, dict) else {}
    return payload.get("turn_id") == turn_id


def _ensure_specialist_user_message(
    session: Session,
    *,
    kind: str,
    resource_id: str,
    org_id: int,
    turn_id: str,
    request_payload: Mapping[str, Any],
    created_at: datetime | None = None,
) -> int | None:
    """Persist an accepted user prompt exactly once before long agent work.

    Specialist workers run independently from their initiating HTTP stream.
    Saving the prompt at acceptance keeps the visible user bubble durable when
    the browser navigates away immediately, and gives terminal receipts their
    original request even if the worker later crashes.
    """
    mapping = _SPECIALIST_RESOURCE_MESSAGES.get(kind)
    if mapping is None:
        return None
    resource_model, message_model, foreign_key = mapping
    resource = _specialist_resource_row(
        session, resource_model, resource_id=resource_id, org_id=org_id
    )
    if resource is None:
        return None
    content_key = "message" if kind == "manuscript" else "question"
    content = str(request_payload.get(content_key) or "").strip()
    if not content:
        return None
    existing = session.scalar(
        select(message_model).where(
            getattr(message_model, foreign_key) == resource.id,
            message_model.org_id == org_id,
            message_model.role == "user",
            message_model.payload["turn_id"].as_string() == turn_id,
        )
    )
    if existing is not None:
        return int(existing.id)
    payload: dict[str, Any] = {"turn_id": turn_id}
    if kind == "manuscript":
        active_path = str(request_payload.get("active_path") or "main.tex")
        payload["active_path"] = active_path
        selection = request_payload.get("selection")
        if isinstance(selection, Mapping):
            payload["selection"] = dict(selection)
    message = message_model(
        org_id=org_id,
        role="user",
        content=content,
        payload=payload,
        **{"created_at": created_at} if created_at is not None else {},
        **{foreign_key: resource.id},
    )
    session.add(message)
    session.flush()
    return int(message.id)


def _safe_specialist_artifact_href(value: object) -> str:
    href = str(value or "").strip()[:2048]
    if not href or "\\" in href or any(ord(char) < 32 for char in href):
        return ""
    parsed = urlsplit(href)
    if href.startswith("/") and (not href.startswith("//")):
        if parsed.scheme or parsed.netloc:
            return ""
        decoded_path = unquote(parsed.path)
        if (
            "\\" in decoded_path
            or any(part == ".." for part in decoded_path.split("/"))
            or any(ord(char) < 32 for char in decoded_path)
        ):
            return ""
        if any(decoded_path.startswith(prefix) for prefix in _SPECIALIST_ARTIFACT_APP_PREFIXES):
            return href
        return ""
    configured_origins: set[tuple[str, str | None, int | None]] = set()
    for configured in (get_settings().app_url, get_settings().site_url):
        candidate = urlsplit(configured)
        if candidate.scheme in {"http", "https"} and candidate.hostname:
            configured_origins.add((candidate.scheme, candidate.hostname, candidate.port))
    if (
        (parsed.scheme, parsed.hostname, parsed.port) in configured_origins
        and parsed.username is None
        and parsed.password is None
    ):
        return href
    return ""


def _normalize_specialist_artifacts(value: object) -> list[dict[str, Any]]:
    """Bound and allowlist the public artifact envelope."""
    if not isinstance(value, list):
        return []
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw in value[:200]:
        if not isinstance(raw, Mapping):
            continue
        artifact_id = str(raw.get("id") or "").strip()[:200]
        title = str(raw.get("title") or "").strip()[:500]
        kind = str(raw.get("kind") or "file").strip().lower()[:40]
        href = _safe_specialist_artifact_href(raw.get("href"))
        if (
            not artifact_id
            or not title
            or kind not in _SPECIALIST_ARTIFACT_KINDS
            or (not href)
            or any(ord(char) < 32 for char in artifact_id)
        ):
            continue
        identity = (kind, artifact_id)
        if identity in seen:
            continue
        artifact: dict[str, Any] = {
            "id": artifact_id,
            "title": title,
            "kind": kind,
            "href": href,
        }
        filename = str(raw.get("filename") or "").strip()[:300]
        if filename and "\\" not in filename and (filename == Path(filename).name):
            artifact["filename"] = filename
        mime_type = str(raw.get("mime_type") or "").strip().lower()[:120]
        if re.fullmatch("[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*", mime_type):
            artifact["mime_type"] = mime_type
        byte_size = raw.get("byte_size")
        if isinstance(byte_size, int) and (not isinstance(byte_size, bool)) and (byte_size >= 0):
            artifact["byte_size"] = min(byte_size, 10000000000000)
        seen.add(identity)
        normalized.append(artifact)
        if len(normalized) >= 50:
            break
    return normalized


def _persist_specialist_events(
    *,
    kind: str,
    resource_id: str,
    org_id: int,
    message_id: int | None,
    events: Sequence[Mapping[str, Any]],
    artifacts: Sequence[Mapping[str, Any]] = (),
) -> None:
    """Attach the visible activity ledger to the exact saved assistant turn.

    Looking up the latest assistant message is unsafe when the same workspace
    is open in more than one browser tab.  Every canonical specialist handler
    therefore returns its persisted message id and the stream adapter updates
    that row only.
    """
    mapping = _SPECIALIST_RESOURCE_MESSAGES.get(kind)
    if mapping is None:
        return
    resource_model, message_model, foreign_key = mapping
    with db_session() as session:
        resource = _specialist_resource_row(
            session, resource_model, resource_id=resource_id, org_id=org_id
        )
        if resource is None:
            return
        if message_id is None:
            return
        message = session.get(message_model, message_id)
        if message is None:
            return
        if (
            getattr(message, foreign_key) != resource.id
            or message.org_id != org_id
            or message.role != "assistant"
        ):
            return
        payload = dict(message.payload or {})
        payload["agent_events"] = [dict(event) for event in events]
        normalized_artifacts = _normalize_specialist_artifacts(list(artifacts))
        if normalized_artifacts:
            payload["artifacts"] = normalized_artifacts
        message.payload = payload


def _is_specialist_terminal_receipt(message: Any) -> bool:
    payload = message.payload if isinstance(message.payload, dict) else {}
    return isinstance(payload.get(_SPECIALIST_TERMINAL_RECEIPT_KEY), dict)


def _specialist_history_message_visible(message: Any, *, user_id: int) -> bool:
    """Keep ordinary shared chat intact while terminal receipts stay private."""
    payload = message.payload if isinstance(message.payload, dict) else {}
    receipt = payload.get(_SPECIALIST_TERMINAL_RECEIPT_KEY)
    if not isinstance(receipt, dict):
        return True
    owner_user_id = receipt.get("owner_user_id")
    return (
        isinstance(owner_user_id, int)
        and (not isinstance(owner_user_id, bool))
        and (owner_user_id == user_id)
    )


def _persist_specialist_terminal_receipt(session: Session, *, row_id: int) -> int | None:
    """Materialize one idempotent assistant-history row for a terminal failure.

    The turn row is the serialization point and stores the resulting message id
    in its private result envelope. The receipt itself contains only the fixed
    API-owned terminal sentence and the complete public event ledger; no model
    output, prompt, provider detail, or capacity operation is repeated.
    """
    row = session.scalar(select(AgentTurnRow).where(AgentTurnRow.id == row_id).with_for_update())
    if row is None or row.status not in _SPECIALIST_TERMINAL_RECEIPT_CONTENT:
        return None
    mapping = _SPECIALIST_RESOURCE_MESSAGES.get(row.resource_kind)
    if mapping is None:
        return None
    resource_model, message_model, foreign_key = mapping
    resource = _specialist_resource_row(
        session, resource_model, resource_id=row.resource_id, org_id=row.org_id
    )
    if resource is None:
        return None
    terminal_content = _SPECIALIST_TERMINAL_RECEIPT_CONTENT[row.status]
    event_rows = session.scalars(
        select(AgentEventRow)
        .where(AgentEventRow.org_id == row.org_id, AgentEventRow.turn_id == row.id)
        .order_by(AgentEventRow.sequence)
    ).all()
    safe_events: list[dict[str, Any]] = []
    for event_row in event_rows:
        safe_event = safe_event_value(dict(event_row.payload or {}))
        if isinstance(safe_event, dict):
            safe_events.append(safe_event)
    receipt_metadata = {
        "turn_id": row.turn_id,
        "status": row.status,
        "owner_user_id": row.user_id,
    }
    receipt_payload = {
        "turn_id": row.turn_id,
        "terminal_status": row.status,
        "agent_events": safe_events,
        _SPECIALIST_TERMINAL_RECEIPT_KEY: receipt_metadata,
    }
    private_result = dict(row.result or {})
    stored_message_id = private_result.get("terminal_receipt_message_id")
    message = (
        session.get(message_model, stored_message_id)
        if isinstance(stored_message_id, int) and (not isinstance(stored_message_id, bool))
        else None
    )
    if message is None:
        candidates = session.scalars(
            select(message_model).where(
                getattr(message_model, foreign_key) == resource.id,
                message_model.org_id == row.org_id,
                message_model.role == "assistant",
            )
        ).all()
        message = next(
            (
                candidate
                for candidate in candidates
                if isinstance(candidate.payload, dict)
                and isinstance(candidate.payload.get(_SPECIALIST_TERMINAL_RECEIPT_KEY), dict)
                and (
                    candidate.payload[_SPECIALIST_TERMINAL_RECEIPT_KEY].get("turn_id")
                    == row.turn_id
                )
            ),
            None,
        )
    if message is None:
        message = message_model(
            org_id=row.org_id,
            role="assistant",
            content=terminal_content,
            payload=receipt_payload,
            created_at=row.finished_at or row.created_at,
            **{foreign_key: resource.id},
        )
        session.add(message)
        session.flush()
    else:
        if (
            getattr(message, foreign_key) != resource.id
            or message.org_id != row.org_id
            or message.role != "assistant"
        ):
            return None
        message.content = terminal_content
        message.payload = receipt_payload
    private_result["terminal_receipt_message_id"] = message.id
    row.result = private_result
    return int(message.id)


def _persist_specialist_terminal_receipts_for_history(
    session: Session, *, kind: str, resource_id: str, org_id: int, user_id: int
) -> None:
    """Backfill caller-owned receipts, including turns older than the latest."""
    turns = session.scalars(
        select(AgentTurnRow)
        .where(
            AgentTurnRow.org_id == org_id,
            AgentTurnRow.user_id == user_id,
            AgentTurnRow.resource_kind == kind,
            AgentTurnRow.resource_id == resource_id,
            AgentTurnRow.status.in_(tuple(_SPECIALIST_TERMINAL_RECEIPT_CONTENT)),
        )
        .order_by(AgentTurnRow.created_at, AgentTurnRow.id)
    ).all()
    for turn in turns:
        receipt_id = dict(turn.result or {}).get("terminal_receipt_message_id")
        if isinstance(receipt_id, int) and (not isinstance(receipt_id, bool)):
            continue
        _persist_specialist_terminal_receipt(session, row_id=turn.id)


_AGENT_TURN_CANCEL_EVENTS: dict[tuple[int, str], threading.Event] = {}


_AGENT_TURN_CANCEL_EVENTS_LOCK = threading.Lock()


_AGENT_TURN_HEARTBEAT_SECONDS = 5.0


_AGENT_TURN_STALE_PROBE_SECONDS = 5.0


def _agent_turn_cancel_event(org_id: int, turn_id: str) -> threading.Event:
    key = (org_id, turn_id)
    with _AGENT_TURN_CANCEL_EVENTS_LOCK:
        return _AGENT_TURN_CANCEL_EVENTS.setdefault(key, threading.Event())


def _signal_agent_turn_cancel(org_id: int, turn_id: str) -> None:
    with _AGENT_TURN_CANCEL_EVENTS_LOCK:
        event = _AGENT_TURN_CANCEL_EVENTS.get((org_id, turn_id))
    if event is not None:
        event.set()


def _release_agent_turn_cancel_event(org_id: int, turn_id: str) -> None:
    with _AGENT_TURN_CANCEL_EVENTS_LOCK:
        _AGENT_TURN_CANCEL_EVENTS.pop((org_id, turn_id), None)


def _agent_turn_has_event(session: Session, row_id: int, event: str) -> bool:
    return (
        session.scalar(
            select(AgentEventRow.id).where(
                AgentEventRow.turn_id == row_id, AgentEventRow.event == event
            )
        )
        is not None
    )


def _reap_stale_agent_turn(session: Session, row_id: int) -> bool:
    """Terminalize an orphaned worker and append its replayable final event."""
    if not expire_stale_agent_turn(session, row_id):
        return False
    row = session.get(AgentTurnRow, row_id)
    if row is not None and (not _agent_turn_has_event(session, row_id, "turn.failed")):
        append_agent_event(
            session,
            row_id,
            event="turn.failed",
            payload={
                "message": row.error_message or "The previous agent worker could not be resumed."
            },
        )
    _persist_specialist_terminal_receipt(session, row_id=row_id)
    return True


def _agent_turn_stream_response(
    *, row_id: int, turn_id: str, last_event_id: int
) -> StreamingResponse:
    """Replay and follow one durable turn without owning its worker.

    The generator only reads the database event ledger. Closing this HTTP
    response therefore never cancels or otherwise controls the specialist
    worker that owns the turn. A later request can replay from the beginning
    or continue from the standard ``Last-Event-ID`` cursor.
    """

    def stream() -> Iterator[str]:
        yield ": connected\n\n"
        with db_session() as session:
            event_count = session.scalar(
                select(AgentTurnRow.event_count).where(AgentTurnRow.id == row_id)
            )
        current_event_count = int(event_count or 0)
        cursor = last_event_id if 0 <= last_event_id <= current_event_count else 0
        last_heartbeat = time.monotonic()
        last_stale_probe = 0.0
        while True:
            with db_session() as session:
                now = time.monotonic()
                if now - last_stale_probe >= _AGENT_TURN_STALE_PROBE_SECONDS:
                    _reap_stale_agent_turn(session, row_id)
                    last_stale_probe = now
                events = agent_events_after(session, row_id, sequence=cursor)
                status = session.scalar(
                    select(AgentTurnRow.status).where(AgentTurnRow.id == row_id)
                )
                terminal_sequence = (
                    session.scalar(
                        select(AgentEventRow.sequence).where(
                            AgentEventRow.turn_id == row_id,
                            AgentEventRow.event == f"turn.{status}",
                        )
                    )
                    if status in AGENT_TURN_TERMINAL
                    else None
                )
            for event in events:
                cursor = max(cursor, int(event.get("id") or 0))
                event_name = str(event.get("event") or "activity")
                serialized = json.dumps(event, ensure_ascii=False, default=str)
                yield f"id: {cursor}\nevent: {event_name}\ndata: {serialized}\n\n"
            if status is None:
                return
            if (
                status in AGENT_TURN_TERMINAL
                and (not events)
                and (terminal_sequence is not None)
                and (terminal_sequence <= cursor)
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
            "X-Agent-Turn-ID": turn_id,
        },
    )


def _specialist_chat_sync(
    *,
    kind: str,
    resource_id: str,
    org_id: int,
    user_id: int,
    turn_id: str,
    request_payload: Mapping[str, Any],
    worker: Callable[[], Mapping[str, Any]],
    authorize: Callable[[Session], object] | None = None,
) -> dict[str, Any]:
    """Give legacy synchronous specialist requests one whole-request lease."""
    try:
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if authorize is not None:
                resource = authorize(session)
                resource_model: Any = type(resource)
                resource_row_id = getattr(resource, "id", None)
                if resource_row_id is not None:
                    session.scalar(
                        select(resource_model)
                        .where(resource_model.id == resource_row_id)
                        .with_for_update()
                    )
            reservation = reserve_agent_turn(
                session,
                org_id=org_id,
                user_id=user_id,
                resource_kind=kind,
                resource_id=resource_id,
                turn_id=turn_id,
                request_hash=agent_turn_request_hash(request_payload),
            )
            if reservation.created or reservation.status == "queued":
                claim_agent_turn(session, reservation.row_id)
                append_agent_event(
                    session,
                    reservation.row_id,
                    event="turn.started",
                    payload={"label": "Agent turn started"},
                )
            elif reservation.status == "completed":
                completed = session.get(AgentTurnRow, reservation.row_id)
                return dict(completed.result or {}) if completed is not None else {}
            elif reservation.status in {"cancelled", "failed"}:
                raise HTTPException(409, f"this agent turn already {reservation.status}")
            else:
                raise HTTPException(409, "this agent turn is already running")
    except AgentTurnOwnershipError as exc:
        raise HTTPException(404, "agent turn not found") from exc
    except AgentTurnConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except AgentTurnActiveError as exc:
        detail = {"message": "another agent turn is already running"}
        if exc.turn_id is not None:
            detail["turn_id"] = exc.turn_id
        raise HTTPException(409, detail) from exc
    except IntegrityError as exc:
        raise HTTPException(409, "this agent turn already exists") from exc
    row_id = reservation.row_id
    heartbeat_stop = threading.Event()

    def finish_sync_turn(
        status: str,
        *,
        result: Mapping[str, Any] | None = None,
        error_message: str | None = None,
    ) -> str:
        with db_session() as session:
            resolved = finish_agent_turn(
                session,
                row_id,
                status=status,
                result=result,
                error_message=error_message,
            )
            if session.get(AgentTurnRow, row_id) is None:
                return resolved
            terminal_event = f"turn.{resolved}"
            if not _agent_turn_has_event(session, row_id, terminal_event):
                if resolved == "completed":
                    payload: dict[str, Any] = {"result": dict(result or {})}
                elif resolved == "cancelled":
                    payload = {
                        "status": "cancelled",
                        "message": "The agent stopped at a safe checkpoint.",
                    }
                else:
                    payload = {"message": error_message or "The agent could not finish this turn."}
                append_agent_event(
                    session,
                    row_id,
                    event=terminal_event,
                    payload=payload,
                    trusted_payload=resolved == "completed",
                )
            return resolved

    def maintain_lease() -> None:
        while not heartbeat_stop.wait(_AGENT_TURN_HEARTBEAT_SECONDS):
            try:
                with db_session() as session:
                    if not heartbeat_agent_turn(session, row_id):
                        return
            except Exception:
                logging.getLogger(__name__).warning(
                    "synchronous specialist heartbeat failed",
                    extra={"kind": kind, "turn_id": turn_id},
                    exc_info=True,
                )

    heartbeat_thread = threading.Thread(
        target=maintain_lease,
        daemon=True,
        name=f"sync-agent-heartbeat-{kind}-{turn_id[:8]}",
    )
    heartbeat_thread.start()
    try:
        with agent_turn_lease_scope(row_id):
            result = dict(worker())
    except LLMCancelledError:
        finish_sync_turn("cancelled", error_message="The agent was stopped.")
        raise
    except Exception:
        finish_sync_turn("failed", error_message="The agent could not finish this turn.")
        raise
    else:
        resolved = finish_sync_turn("completed", result=result)
        if resolved != "completed":
            raise HTTPException(409, "the agent turn did not complete")
        return result
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=1.0)


def _specialist_chat_sse(
    *,
    kind: str,
    resource_id: str,
    org_id: int,
    user_id: int,
    turn_id: str,
    request_payload: Mapping[str, Any],
    last_event_id: int,
    worker: Callable[[], Mapping[str, Any]],
    authorize: Callable[[Session], object] | None = None,
) -> StreamingResponse:
    """Run or reconnect to a durable, replayable specialist-agent turn."""
    request_hash = agent_turn_request_hash(request_payload)
    try:
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if authorize is not None:
                resource = authorize(session)
                resource_model: Any = type(resource)
                resource_row_id = getattr(resource, "id", None)
                if resource_row_id is not None:
                    session.scalar(
                        select(resource_model)
                        .where(resource_model.id == resource_row_id)
                        .with_for_update()
                    )
            reservation = reserve_agent_turn(
                session,
                org_id=org_id,
                user_id=user_id,
                resource_kind=kind,
                resource_id=resource_id,
                turn_id=turn_id,
                request_hash=request_hash,
            )
            start_worker = reservation.created
            if reservation.status == "queued":
                claim_agent_turn(session, reservation.row_id)
                start_worker = True
            elif reservation.status in AGENT_TURN_TERMINAL:
                terminal_event = f"turn.{reservation.status}"
                if not _agent_turn_has_event(session, reservation.row_id, terminal_event):
                    terminal_payload: dict[str, Any]
                    if reservation.status == "completed":
                        row = session.get(AgentTurnRow, reservation.row_id)
                        terminal_payload = {"result": dict(row.result or {}) if row else {}}
                    elif reservation.status == "cancelled":
                        terminal_payload = {"status": "cancelled"}
                    else:
                        row = session.get(AgentTurnRow, reservation.row_id)
                        terminal_payload = {
                            "message": row.error_message
                            if row and row.error_message
                            else "The previous agent worker could not be resumed."
                        }
                    append_agent_event(
                        session,
                        reservation.row_id,
                        event=terminal_event,
                        payload=terminal_payload,
                        trusted_payload=True,
                    )
                if reservation.status in _SPECIALIST_TERMINAL_RECEIPT_CONTENT:
                    _persist_specialist_terminal_receipt(session, row_id=reservation.row_id)
            accepted_turn = session.get(AgentTurnRow, reservation.row_id)
            _ensure_specialist_user_message(
                session,
                kind=kind,
                resource_id=resource_id,
                org_id=org_id,
                turn_id=turn_id,
                request_payload=request_payload,
                created_at=accepted_turn.created_at if accepted_turn is not None else None,
            )
    except AgentTurnOwnershipError as exc:
        raise HTTPException(404, "agent turn not found") from exc
    except AgentTurnConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except AgentTurnActiveError as exc:
        detail = {"message": "another agent turn is already running"}
        if exc.turn_id is not None:
            detail["turn_id"] = exc.turn_id
        raise HTTPException(409, detail) from exc
    except IntegrityError as exc:
        raise HTTPException(409, "this agent turn already exists") from exc
    row_id = reservation.row_id
    event_log: list[dict[str, Any]] = []
    event_lock = threading.Lock()
    cancel_event = _agent_turn_cancel_event(org_id, turn_id) if start_worker else None
    cancel_probe_lock = threading.Lock()
    last_cancel_probe = 0.0

    def cancelled() -> bool:
        nonlocal last_cancel_probe
        if cancel_event is None:
            return False
        if cancel_event.is_set():
            return True
        now = time.monotonic()
        with cancel_probe_lock:
            if cancel_event.is_set():
                return True
            if now - last_cancel_probe < 0.15:
                return False
            last_cancel_probe = now
            with db_session() as session:
                is_cancelled = agent_turn_cancelled(session, row_id)
            if is_cancelled:
                cancel_event.set()
            return is_cancelled

    def publish(event: dict[str, Any], *, trusted_payload: bool = False) -> dict[str, Any]:
        event_name = str(event.get("event") or "activity")
        payload = {key: value for key, value in event.items() if key != "event"}
        with db_session() as session:
            body = append_agent_event(
                session,
                row_id,
                event=event_name,
                payload=payload,
                trusted_payload=trusted_payload,
            )
        with event_lock:
            event_log.append(body)
        return body

    def finish_and_publish(
        *,
        status: str,
        result: Mapping[str, Any] | None = None,
        error_message: str | None = None,
    ) -> str:
        with db_session() as session:
            resolved = finish_agent_turn(
                session,
                row_id,
                status=status,
                result=result,
                error_message=error_message,
            )
            terminal_event = f"turn.{resolved}"
            body: dict[str, Any] | None = None
            if not _agent_turn_has_event(session, row_id, terminal_event):
                if resolved == "completed":
                    terminal_payload: dict[str, Any] = {"result": dict(result or {})}
                elif resolved == "cancelled":
                    terminal_payload = {
                        "status": "cancelled",
                        "message": "The agent stopped at a safe checkpoint.",
                    }
                else:
                    terminal_payload = {
                        "message": error_message or "The agent could not finish this turn."
                    }
                body = append_agent_event(
                    session,
                    row_id,
                    event=terminal_event,
                    payload=terminal_payload,
                    trusted_payload=resolved == "completed",
                )
            if resolved in _SPECIALIST_TERMINAL_RECEIPT_CONTENT:
                _persist_specialist_terminal_receipt(session, row_id=row_id)
        if body is not None:
            with event_lock:
                event_log.append(body)
        return resolved

    def publish_agent_event(event: dict[str, Any]) -> None:
        publish(event)

    def maintain_worker_lease(stop: threading.Event) -> None:
        while not stop.wait(_AGENT_TURN_HEARTBEAT_SECONDS):
            try:
                with db_session() as session:
                    live = heartbeat_agent_turn(session, row_id)
            except Exception:
                logging.getLogger(__name__).warning(
                    "specialist agent heartbeat failed",
                    extra={"kind": kind, "turn_id": turn_id},
                    exc_info=True,
                )
                continue
            if not live:
                return

    def execute() -> None:
        heartbeat_stop = threading.Event()
        heartbeat_thread = threading.Thread(
            target=maintain_worker_lease,
            args=(heartbeat_stop,),
            daemon=True,
            name=f"agent-heartbeat-{kind}-{turn_id[:8]}",
        )
        heartbeat_thread.start()
        try:
            if cancelled():
                raise LLMCancelledError("agent turn cancelled before start")
            publish({"event": "turn.started", "label": "Agent turn started"})
            with (
                agent_turn_lease_scope(row_id),
                agent_cancellation_scope(cancelled),
                agent_event_sink(publish_agent_event),
            ):
                result = dict(worker())
            if cancelled():
                raise LLMCancelledError("agent turn cancelled")
            for event in _specialist_change_events(kind, result):
                with event_lock:
                    duplicate = any(
                        existing.get("event") == event.get("event")
                        and existing.get("label") == event.get("label")
                        and (
                            existing.get("operation") == event.get("operation")
                            or str(existing.get("tool") or "").endswith(
                                f".{event.get('operation')}"
                            )
                            or any(
                                key in existing
                                for key in (
                                    "before",
                                    "after",
                                    "input",
                                    "output",
                                )
                            )
                        )
                        for existing in event_log
                    )
                if not duplicate:
                    publish(event)
            with event_lock:
                completed_tools = sum(event.get("event") == "tool.completed" for event in event_log)
                applied_changes = sum(
                    event.get("event") == "change.completed" for event in event_log
                )
                proposed_changes = sum(
                    event.get("event") == "change.proposed" for event in event_log
                )
                completed_checks = sum(
                    event.get("event") == "checkpoint.completed" for event in event_log
                )
                has_answer_message = any(
                    event.get("event") == "answer.completed" and event.get("message")
                    for event in event_log
                )
            if not has_answer_message:
                publish(
                    {
                        "event": "answer.completed",
                        "label": "Response ready",
                        "message": str(result.get("answer") or result.get("reply") or ""),
                        "detail": "The agent reached a terminal response after the visible tool results and server-owned checks shown above.",
                        "output": {
                            "completed_tools": completed_tools,
                            "applied_changes": applied_changes,
                            "proposed_changes": proposed_changes,
                            "completed_checks": completed_checks,
                        },
                    }
                )
            with event_lock:
                persisted_events = [
                    event
                    for event in event_log
                    if event.get("event") not in {"turn.started", "turn.completed"}
                ]
            raw_message_id = result.get("message_id") or result.get("id")
            message_id = int(raw_message_id) if isinstance(raw_message_id, (int, str)) else None
            artifacts = _normalize_specialist_artifacts(result.get("artifacts"))
            if artifacts:
                result["artifacts"] = artifacts
            else:
                result.pop("artifacts", None)
            _persist_specialist_events(
                kind=kind,
                resource_id=resource_id,
                org_id=org_id,
                message_id=message_id,
                events=persisted_events,
                artifacts=artifacts,
            )
            result["agent_events"] = persisted_events
            finish_and_publish(status="completed", result=result)
        except (AgentTurnLeaseLostError, LLMCancelledError):
            finish_and_publish(status="cancelled")
        except Exception:
            logging.getLogger(__name__).exception(
                "specialist agent turn failed", extra={"kind": kind, "turn_id": turn_id}
            )
            message = "The agent could not finish this turn. Your workspace state is preserved."
            finish_and_publish(status="failed", error_message=message)
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=0.25)
            _release_agent_turn_cancel_event(org_id, turn_id)

    if start_worker:
        threading.Thread(target=execute, daemon=True, name=f"agent-{kind}-{turn_id[:8]}").start()
    return _agent_turn_stream_response(row_id=row_id, turn_id=turn_id, last_event_id=last_event_id)


class SpecialistTurnRequest(BaseModel):
    """Client-stable identity shared by streamed specialist requests."""

    turn_id: str = Field(
        default_factory=lambda: new_public_id(20),
        pattern="^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$",
    )

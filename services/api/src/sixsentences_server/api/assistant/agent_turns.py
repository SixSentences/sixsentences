"""Assistant service: agent turns routes (5 operations under /agent)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from sixsentences_server.agent.ledger import append_agent_event, request_agent_turn_cancel
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.agent_turns import (
    _SPECIALIST_TERMINAL_RECEIPT_CONTENT,
    _agent_turn_has_event,
    _agent_turn_stream_response,
    _persist_specialist_terminal_receipt,
    _reap_stale_agent_turn,
    _signal_agent_turn_cancel,
)
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.http import _last_sse_event_id
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import AgentTurnRow, db_session


def _agent_turn_visible_to_context(row: AgentTurnRow, ctx: AuthContext) -> bool:
    """Keep creator-private agent output visible only to its creator."""
    return row.user_id == ctx.user_id


def _agent_turn_state(row: AgentTurnRow) -> dict[str, Any]:
    """Serialize reconnect metadata without exposing internal request state."""
    return {
        "turn_id": row.turn_id,
        "resource_kind": row.resource_kind,
        "resource_id": row.resource_id,
        "status": row.status,
        "last_event_id": row.event_count,
        "result": row.result if row.status == "completed" else None,
        "error_message": row.error_message if row.status == "failed" else None,
        "created_at": row.created_at.isoformat(),
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
    }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the agent turns routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/agent/turns/latest")
    def get_latest_agent_turn(
        resource_kind: str = Query(min_length=1, max_length=32),
        resource_id: str = Query(min_length=1, max_length=64),
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any] | None:
        """Find the newest caller-owned ledger, including terminal failures.

        Successful turns are normally already represented by their persisted
        assistant message. The stable turn id lets clients deduplicate that
        history. Failed and cancelled turns also have private assistant-history
        receipts; this endpoint remains their direct recovery metadata path.
        """
        with db_session() as session:
            row = session.scalar(
                select(AgentTurnRow)
                .where(
                    AgentTurnRow.org_id == ctx.org_id,
                    AgentTurnRow.user_id == ctx.user_id,
                    AgentTurnRow.resource_kind == resource_kind,
                    AgentTurnRow.resource_id == resource_id,
                )
                .order_by(AgentTurnRow.created_at.desc(), AgentTurnRow.id.desc())
                .limit(1)
            )
            if row is not None:
                _reap_stale_agent_turn(session, row.id)
            return _agent_turn_state(row) if row is not None else None

    @router.get("/agent/turns/active")
    def get_active_agent_turn(
        resource_kind: str = Query(min_length=1, max_length=32),
        resource_id: str = Query(min_length=1, max_length=64),
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any] | None:
        """Find the caller's active turn after workspace navigation or reload.

        Returning ``null`` is intentional: absence is normal, while a found
        turn includes the stable id needed to attach to its independent event
        stream. Turns owned by another member remain undiscoverable.
        """
        with db_session() as session:
            row = session.scalar(
                select(AgentTurnRow).where(
                    AgentTurnRow.org_id == ctx.org_id,
                    AgentTurnRow.user_id == ctx.user_id,
                    AgentTurnRow.resource_kind == resource_kind,
                    AgentTurnRow.resource_id == resource_id,
                    AgentTurnRow.active_slot == 1,
                    AgentTurnRow.status.in_(("queued", "running", "cancel_requested")),
                )
            )
            if row is not None and _reap_stale_agent_turn(session, row.id):
                return None
            return _agent_turn_state(row) if row is not None else None

    @router.get("/agent/turns/{turn_id}")
    def get_agent_turn(turn_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """Return reconnect metadata for one caller-owned specialist turn."""
        with db_session() as session:
            row = session.scalar(
                select(AgentTurnRow).where(
                    AgentTurnRow.org_id == ctx.org_id, AgentTurnRow.turn_id == turn_id
                )
            )
            if row is None or not _agent_turn_visible_to_context(row, ctx):
                raise HTTPException(404, "agent turn not found")
            _reap_stale_agent_turn(session, row.id)
            return _agent_turn_state(row)

    @router.get("/agent/turns/{turn_id}/events/stream")
    def stream_agent_turn_events(
        turn_id: str, request: Request, ctx: AuthContext = Depends(require_auth)
    ) -> StreamingResponse:
        """Replay or follow an accepted turn without resubmitting its prompt."""
        with db_session() as session:
            row = session.scalar(
                select(AgentTurnRow).where(
                    AgentTurnRow.org_id == ctx.org_id, AgentTurnRow.turn_id == turn_id
                )
            )
            if row is None or not _agent_turn_visible_to_context(row, ctx):
                raise HTTPException(404, "agent turn not found")
            row_id = row.id
            resolved_turn_id = row.turn_id
        return _agent_turn_stream_response(
            row_id=row_id,
            turn_id=resolved_turn_id,
            last_event_id=_last_sse_event_id(request),
        )

    @router.post("/agent/turns/{turn_id}/stop")
    def stop_agent_turn(turn_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, str]:
        """Request cooperative cancellation at the next safe agent checkpoint."""
        with db_session() as session:
            row = session.scalar(
                select(AgentTurnRow).where(
                    AgentTurnRow.org_id == ctx.org_id, AgentTurnRow.turn_id == turn_id
                )
            )
            if row is None or not _agent_turn_visible_to_context(row, ctx):
                raise HTTPException(404, "agent turn not found")
            _signal_agent_turn_cancel(ctx.org_id, turn_id)
            status = request_agent_turn_cancel(session, row.id)
            if status == "cancelled" and (
                not _agent_turn_has_event(session, row.id, "turn.cancelled")
            ):
                append_agent_event(
                    session,
                    row.id,
                    event="turn.cancelled",
                    payload={
                        "status": "cancelled",
                        "message": "The queued agent turn was stopped before it began.",
                    },
                )
            if status in _SPECIALIST_TERMINAL_RECEIPT_CONTENT:
                _persist_specialist_terminal_receipt(session, row_id=row.id)
        _signal_agent_turn_cancel(ctx.org_id, turn_id)
        return {"turn_id": turn_id, "status": status}

    return router

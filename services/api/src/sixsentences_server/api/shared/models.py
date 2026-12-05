"""Models helpers used by several services; they become service APIs once databases separate."""

import contextlib
from collections.abc import Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.agent.events import current_agent_cancel_check
from sixsentences_server.agent.ledger import AgentTurnLeaseLostError, fence_agent_turn
from sixsentences_server.config import Settings, get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import CapacityReservationRow, Org
from sixsentences_server.core.entitlements import (
    EntitlementError,
    action_budget,
    attach_action_usage_sink,
    begin_ai_action,
    consume_action_capacity,
    finish_ai_action,
)
from sixsentences_server.llm.base import BudgetGovernor, LLMCancelledError, LLMConfigError
from sixsentences_server.llm.models import AUTO_ID, ChatModel, pinned_ref, resolve_chat_model
from sixsentences_server.llm.pool import LLMPool


def _resolve_chat_model_for(session: Session, ctx: AuthContext, model_id: str | None) -> ChatModel:
    """Resolve a model from the fixed catalog before provider egress."""
    del session, ctx
    return resolve_chat_model(model_id, allow_locked=True)


def _build_pool(settings: Settings) -> LLMPool | None:
    try:
        pool = LLMPool.from_environment(
            BudgetGovernor(limit_usd=settings.llm_budget_usd),
            routing_json=settings.llm_routing,
        )
    except LLMConfigError:
        return None
    return pool if pool.clients else None


def _pinned_pool(pool: LLMPool | None, model_id: str) -> LLMPool | None:
    """Resolve historical selections to the actual private Gemini model."""
    if pool is None:
        return None
    if not hasattr(pool, "pinned"):
        return pool
    if isinstance(pool, LLMPool) and set(pool.clients) == {"mock"}:
        return pool
    ref = pinned_ref(resolve_chat_model(model_id, allow_locked=True))
    if ref is None:
        return pool
    try:
        return pool.pinned(ref)
    except LLMConfigError:
        return None


def _build_scoped_pool(
    session: Session,
    org: Org,
    *,
    action_id: str,
    resource_type: str,
    resource_id: str | int,
    model_id: str = AUTO_ID,
    run_id: int | None = None,
    isolated_usage: bool = False,
) -> LLMPool | None:
    """One cost-governed pool shared by every AI-backed product surface."""
    reservation = session.scalar(
        select(CapacityReservationRow).where(
            CapacityReservationRow.action_id == action_id,
            CapacityReservationRow.org_id == org.id,
        )
    )
    if reservation is None or reservation.status != "active":
        raise EntitlementError("This AI action no longer has an active budget.")
    pool = _pinned_pool(_build_pool(get_settings()), model_id)
    if pool is None:
        return None
    pool.budget = action_budget(session, action_id)
    attach_action_usage_sink(
        None if isolated_usage else session,
        pool,
        org_id=org.id,
        action_id=action_id,
        resource_type=resource_type,
        resource_id=resource_id,
        run_id=run_id,
    )
    return pool


@contextlib.contextmanager
def _scoped_action_pool(
    session: Session,
    org: Org,
    *,
    action: str,
    resource_type: str,
    resource_id: str | int,
    model_id: str = AUTO_ID,
    run_id: int | None = None,
    action_id: str | None = None,
    reserve_credits: int = 0,
    settle_reserved_credits: bool = True,
    force_isolated_usage: bool = False,
) -> Iterator[LLMPool]:
    """Lifecycle wrapper for synchronous AI actions on every product surface."""
    try:
        fence_agent_turn(session)
    except AgentTurnLeaseLostError:
        if action_id is not None:
            session.rollback()
            finish_ai_action(session, action_id, status="cancelled")
            session.commit()
        raise
    row = begin_ai_action(
        session,
        org,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        run_id=run_id,
        action_id=action_id,
        reserve_credits=reserve_credits,
    )
    if row.status != "active":
        raise EntitlementError("This AI action has already finished.")
    row_action_id = row.action_id
    session.commit()
    isolated_usage = force_isolated_usage or session.get_bind().dialect.name != "sqlite"
    pool = _build_scoped_pool(
        session,
        org,
        action_id=row_action_id,
        resource_type=resource_type,
        resource_id=resource_id,
        model_id=model_id,
        run_id=run_id,
        isolated_usage=isolated_usage,
    )
    if pool is None:
        finish_ai_action(session, row_action_id, status="failed")
        session.commit()
        raise LLMConfigError("no model provider configured")
    if isolated_usage:
        session.commit()
    pool.cancel_check = current_agent_cancel_check()
    try:
        yield pool
    except AgentTurnLeaseLostError:
        session.rollback()
        finish_ai_action(session, row_action_id, status="cancelled")
        session.commit()
        raise
    except LLMCancelledError:
        session.rollback()
        finish_ai_action(session, row_action_id, status="cancelled")
        session.commit()
        raise
    except Exception:
        finish_ai_action(session, row_action_id, status="failed")
        session.commit()
        raise
    else:
        try:
            fence_agent_turn(session)
        except AgentTurnLeaseLostError:
            session.rollback()
            finish_ai_action(session, row_action_id, status="cancelled")
            session.commit()
            raise
        if reserve_credits and settle_reserved_credits:
            consume_action_capacity(
                session,
                org,
                action_id=row_action_id,
                credits=reserve_credits,
                action=action,
                run_id=run_id,
                model=model_id,
            )
        finish_ai_action(session, row_action_id)
        session.commit()

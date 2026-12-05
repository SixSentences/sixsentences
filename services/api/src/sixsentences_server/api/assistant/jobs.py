"""Assistant service: jobs helpers."""

import logging

from sqlalchemy import func, select

from sixsentences_server.api.shared.models import _build_scoped_pool
from sixsentences_server.api.shared.runs import (
    _GENERIC_RUN_FAILURE,
    _notify_run,
    _recover_failed_run,
)
from sixsentences_server.core.db import CreditEventRow, Org, Run, db_session
from sixsentences_server.core.entitlements import consume_action_capacity, finish_ai_action
from sixsentences_server.core.models import RunStatus
from sixsentences_server.llm.base import LLMCancelledError
from sixsentences_server.llm.models import AUTO_ID
from sixsentences_server.pipeline.ask import execute_ask


def _execute_ask(run_id: int, model: str = AUTO_ID) -> None:
    """Background task for ask mode: quick retrieval + a grounded chat answer."""
    with db_session() as session:
        run = session.get(Run, run_id)
        if run is None:
            return
        org = session.get(Org, run.org_id)
        assert org is not None
        action_id = str((run.config or {}).get("cost_action_id") or "")
        pool = (
            _build_scoped_pool(
                session,
                org,
                action_id=action_id,
                resource_type="run",
                resource_id=run.id,
                model_id=model,
                run_id=run.id,
            )
            if action_id
            else None
        )
        if pool is not None:

            def ask_cancelled() -> bool:
                """Read cancellation outside the long-lived ask transaction."""
                with db_session() as probe:
                    status = probe.scalar(select(Run.status).where(Run.id == run_id))
                return status is None or status == RunStatus.CANCELLED.value

            pool.cancel_check = ask_cancelled
        try:
            execute_ask(session, run, pool=pool)
            if action_id and run.status == "completed":
                question_already_charged = bool(
                    session.scalar(
                        select(func.count())
                        .select_from(CreditEventRow)
                        .where(
                            CreditEventRow.run_id == run.id,
                            CreditEventRow.action == "question",
                        )
                    )
                )
                if not question_already_charged:
                    question_units = int((run.config or {}).get("question_reserved_units") or 0)
                    if question_units > 0:
                        consume_action_capacity(
                            session,
                            org,
                            action_id=action_id,
                            credits=question_units,
                            action="question",
                            run_id=run.id,
                            model=model,
                        )
        except LLMCancelledError:
            session.rollback()
            run = session.get(Run, run_id)
        except Exception:
            logging.getLogger(__name__).exception("ask run %s failed", run_id)
            run = _recover_failed_run(session, run_id, _GENERIC_RUN_FAILURE)
        finally:
            if action_id and run is not None:
                finish_ai_action(
                    session,
                    action_id,
                    status="settled"
                    if run.status == "completed"
                    else "cancelled"
                    if run.status == "cancelled"
                    else "failed",
                )
    _notify_run(run_id)

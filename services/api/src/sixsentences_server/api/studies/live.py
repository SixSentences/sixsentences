"""Studies service: live helpers."""

import logging
from typing import Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException
from sqlalchemy.orm import Session

from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.studies.helpers import _enqueue_live_analysis
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import create_companion_code, exchange_companion_code
from sixsentences_server.core.db import db_session
from sixsentences_server.interviews.live import install_live_companion_routes
from sixsentences_server.jobs import (
    JobConfigurationError,
    cancel_live_ask_jobs,
    cancel_project_brainstorm_jobs,
    enqueue_job,
)


def _enqueue_live_ask(
    background: BackgroundTasks,
    session: Session,
    ask_id: int,
    org_id: int,
    kind: Literal["ask", "brainstorm"],
) -> None:
    from sixsentences_server.api.studies.jobs import _execute_live_companion_ask

    if get_settings().jobs_backend == "inline":
        background.add_task(_execute_live_companion_ask_inline, ask_id)
        return
    try:
        enqueue_job(
            background,
            _execute_live_companion_ask,
            ask_id,
            session=session,
            timeout_seconds=900 if kind == "brainstorm" else 90,
            max_attempts=3,
            queue_org_id=org_id,
            queue_priority=100,
        )
    except JobConfigurationError as exc:
        raise HTTPException(
            503,
            {
                "code": "ask_queue_unavailable",
                "message": "The live answer queue is temporarily unavailable.",
            },
        ) from exc


def _cancel_live_asks(session: Session, ask_ids: list[int]) -> None:
    cancel_live_ask_jobs(session, ask_ids)


def _enqueue_project_brainstorm(
    background: BackgroundTasks, session: Session, synthesis_id: int, org_id: int
) -> None:
    from sixsentences_server.api.studies.jobs import _execute_project_brainstorm_synthesis

    if get_settings().jobs_backend == "inline":
        background.add_task(_execute_project_brainstorm_synthesis_inline, synthesis_id)
        return
    try:
        enqueue_job(
            background,
            _execute_project_brainstorm_synthesis,
            synthesis_id,
            session=session,
            timeout_seconds=900,
            max_attempts=3,
            queue_org_id=org_id,
            queue_priority=100,
        )
    except JobConfigurationError as exc:
        raise HTTPException(
            503,
            {
                "code": "project_brainstorm_queue_unavailable",
                "message": "The project brainstorm queue is temporarily unavailable.",
            },
        ) from exc


def _cancel_project_brainstorms(session: Session, synthesis_ids: list[int]) -> None:
    cancel_project_brainstorm_jobs(session, synthesis_ids)


def _create_live_pair_code(user_id: int, code_challenge: str, device_name: str | None) -> str:
    with db_session() as session:
        return create_companion_code(session, user_id, code_challenge, device_name)


def _exchange_live_pair_code(raw_code: str, code_verifier: str) -> str | None:
    with db_session() as session:
        return exchange_companion_code(session, raw_code, code_verifier)


def _execute_live_companion_ask_inline(ask_id: int) -> None:
    """Local-only worker wrapper with the same safe terminal receipt as the queue."""
    from sixsentences_server.api.studies.jobs import _execute_live_companion_ask

    try:
        _execute_live_companion_ask(ask_id)
    except Exception:
        logging.getLogger(__name__).exception("inline live companion ask failed")
        with db_session() as session:
            from sixsentences_server.interviews.live import (
                terminalize_live_companion_ask,
            )

            terminalize_live_companion_ask(session, ask_id)


def _execute_project_brainstorm_synthesis_inline(synthesis_id: int) -> None:
    """Local worker wrapper with the durable queue's terminal receipt semantics."""
    from sixsentences_server.api.studies.jobs import _execute_project_brainstorm_synthesis

    try:
        _execute_project_brainstorm_synthesis(synthesis_id)
    except Exception:
        logging.getLogger(__name__).exception("inline project brainstorm synthesis failed")
        with db_session() as session:
            from sixsentences_server.interviews.live import (
                terminalize_project_brainstorm_synthesis,
            )

            terminalize_project_brainstorm_synthesis(session, synthesis_id)


def install_routes(app: FastAPI) -> None:
    """Install the routes this module registers on the application directly."""
    install_live_companion_routes(
        app,
        require_auth=require_auth,
        enqueue_live_ask=_enqueue_live_ask,
        cancel_live_asks=_cancel_live_asks,
        enqueue_project_brainstorm=_enqueue_project_brainstorm,
        cancel_project_brainstorms=_cancel_project_brainstorms,
        enqueue_analysis=_enqueue_live_analysis,
        create_pair_code=_create_live_pair_code,
        exchange_pair_code=_exchange_live_pair_code,
    )

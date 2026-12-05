"""Review service: jobs helpers."""

import logging
from typing import Any

from sixsentences_server.api.review.helpers import (
    _CORPUS_UNAVAILABLE_MESSAGE,
    _block_pubmed_resume,
    _confirmed_persisted_web_search,
    _confirmed_protocol_web_search,
    _execute_extraction_batch,
    _load_import_batches,
    _PubMedRuntimeUnavailableError,
    _record_living_refresh_completion,
    _recover_pubmed_runtime_failure,
    _resume_config_without_unconfirmed_web_search,
)
from sixsentences_server.api.shared.models import _build_scoped_pool
from sixsentences_server.api.shared.runs import (
    _GENERIC_RUN_FAILURE,
    _notify_run,
    _recover_failed_run,
)
from sixsentences_server.config import get_settings
from sixsentences_server.core import control
from sixsentences_server.core.db import Org, ProtocolRow, Run, RunEvent, db_session
from sixsentences_server.core.entitlements import (
    EntitlementError,
    finish_ai_action,
    reactivate_ai_action,
)
from sixsentences_server.core.models import ReviewProtocol, RunStatus
from sixsentences_server.core.state import is_terminal
from sixsentences_server.corpus.duckdb_store import CorpusNotSyncedError, DuckDBCorpus
from sixsentences_server.jobs import terminalize_extraction_action
from sixsentences_server.llm.models import AUTO_ID
from sixsentences_server.pipeline.run import execute_run, resume_run


def _execute(
    run_id: int,
    *,
    query: str | None,
    live: bool,
    pubmed: bool = False,
    screen: bool,
    paper_limit: int,
    screen_limit: int,
    exhaustive: bool,
    acquire: bool = False,
    full_text: bool = False,
    year_from: int | None = None,
    year_to: int | None = None,
    peer_reviewed_only: bool = False,
    web_search: bool = False,
    snowball: bool = False,
    semantic: bool = False,
    retrieval_limit: int = 100000,
    canary_ids: list[str] | None = None,
    gate_protocol: bool = False,
    import_batch_ids: list[int] | None = None,
    model: str = AUTO_ID,
    frozen_protocol: dict[str, Any] | None = None,
) -> None:
    settings = get_settings()
    corpus = DuckDBCorpus(settings.corpus_dir)
    with db_session() as session:
        run = session.get(Run, run_id)
        if run is None:
            return
        if is_terminal(run.status):
            _record_living_refresh_completion(session, run)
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
        imported, imported_meta = _load_import_batches(session, run.org_id, import_batch_ids or [])
        effective_web_search = bool(web_search and _confirmed_persisted_web_search(run.config))
        try:
            if pubmed and not settings.pubmed_ready:
                raise _PubMedRuntimeUnavailableError
            execute_run(
                session,
                run,
                corpus=corpus,
                pool=pool,
                query_override=query,
                imported=imported,
                imported_meta=imported_meta,
                live=live,
                pubmed=pubmed,
                screen=screen,
                paper_limit=paper_limit,
                screen_limit=screen_limit,
                acquire=acquire,
                full_text_screen=full_text,
                year_from=year_from,
                year_to=year_to,
                peer_reviewed_only=peer_reviewed_only,
                web_search=effective_web_search,
                snowball=snowball,
                snowball_rounds=int((run.config or {}).get("snowball_rounds", 2)),
                semantic=semantic,
                retrieval_limit=retrieval_limit,
                exhaustive=exhaustive,
                canary_ids=canary_ids,
                gate_protocol=gate_protocol,
                approved_protocol=(
                    ReviewProtocol.model_validate(frozen_protocol)
                    if frozen_protocol is not None
                    else None
                ),
                approved_protocol_source=(
                    "living_baseline" if frozen_protocol is not None else "human"
                ),
            )
            _record_living_refresh_completion(session, run)
        except _PubMedRuntimeUnavailableError:
            _recover_pubmed_runtime_failure(session, run_id, action_id)
        except CorpusNotSyncedError:
            run = _recover_failed_run(session, run_id, _CORPUS_UNAVAILABLE_MESSAGE)
            if action_id and run is not None:
                finish_ai_action(session, action_id, status="failed")
        except Exception:
            logging.getLogger(__name__).exception("search run %s failed", run_id)
            run = _recover_failed_run(session, run_id, _GENERIC_RUN_FAILURE)
            if action_id and run is not None:
                finish_ai_action(session, action_id, status="failed")
    _notify_run(run_id)


def _execute_extraction(
    run_id: int,
    fields: list[str],
    action_id: str = "",
    *,
    work_ids: list[str] | None = None,
    capacity_costs: list[int] | None = None,
) -> None:
    """Fill extraction results, releasing unused capacity on unexpected failure."""
    try:
        _execute_extraction_batch(run_id, fields, action_id, work_ids, capacity_costs)
    except Exception:
        terminalize_extraction_action(run_id, action_id)
        raise


def _resume(run_id: int, approved_protocol: dict[str, Any], config: dict[str, Any]) -> None:
    """Continue a gated run after the protocol has been approved."""
    settings = get_settings()
    corpus = DuckDBCorpus(settings.corpus_dir)
    with db_session() as session:
        run = session.get(Run, run_id)
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        resume_pubmed = bool((run.config or {}).get("pubmed"))
        if resume_pubmed and not settings.pubmed_ready:
            _block_pubmed_resume(
                session,
                run_id,
                resume_status=RunStatus.AWAITING_PROTOCOL_APPROVAL,
            )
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
                model_id=str((run.config or {}).get("model") or AUTO_ID),
                run_id=run.id,
            )
            if action_id
            else None
        )
        imported, imported_meta = _load_import_batches(
            session, run.org_id, list(config.get("import_batch_ids", []) or [])
        )
        approved = ReviewProtocol.model_validate(approved_protocol)
        effective_web_search = bool(config.get("web_search")) and _confirmed_protocol_web_search(
            run.config, question=run.question, protocol=approved
        )
        if config.get("web_search") and (not effective_web_search):
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run.id,
                    stage="web_search",
                    event="web_search_skipped",
                    payload={
                        "reason": "The approved protocol did not have a matching fresh public-data confirmation.",
                        "resume_scope": "scholarly_sources_only",
                    },
                )
            )
        try:
            resume_run(
                session,
                run,
                corpus=corpus,
                pool=pool,
                approved_protocol=approved,
                live=bool(config.get("live", False)),
                pubmed=resume_pubmed,
                screen=bool(config.get("screen", False)),
                paper_limit=int(config.get("paper_limit") or 0),
                screen_limit=int(config.get("screen_limit") or 0),
                exhaustive=bool(config.get("exhaustive", True)),
                retrieval_limit=int(config.get("retrieval_limit", 100000)),
                canary_ids=list(config.get("canary_ids", []) or []),
                acquire=bool(config.get("acquire", False)),
                full_text_screen=bool(config.get("full_text", False)),
                web_search=effective_web_search,
                snowball=bool(config.get("snowball", False)),
                snowball_rounds=int(config.get("snowball_rounds", 2)),
                semantic=bool(config.get("semantic", False)),
                imported=imported,
                imported_meta=imported_meta,
            )
            _record_living_refresh_completion(session, run)
        except CorpusNotSyncedError as exc:
            logging.getLogger(__name__).warning(
                "gated search run %s has no active corpus: %s", run_id, exc
            )
            run = _recover_failed_run(session, run_id, _CORPUS_UNAVAILABLE_MESSAGE)
            if action_id and run is not None:
                finish_ai_action(session, action_id, status="failed")
        except Exception:
            logging.getLogger(__name__).exception("gated search run %s failed", run_id)
            run = _recover_failed_run(session, run_id, _GENERIC_RUN_FAILURE)
            if action_id and run is not None:
                finish_ai_action(session, action_id, status="failed")
    _notify_run(run_id)


def _resume_paused(run_id: int, *, control_request_id: int | None = None) -> None:
    """Resume a paused run: reuse the persisted protocol (skip synthesis) and let
    the resume-safe stages skip the work already done."""
    settings = get_settings()
    corpus = DuckDBCorpus(settings.corpus_dir)
    with db_session() as session:
        run = session.get(Run, run_id)
        if run is None:
            return
        run = control.lock_run(session, run_id, org_id=run.org_id)
        if run is None or run.status != "paused":
            return
        if control_request_id is not None:
            command = control.latest(session, run_id, org_id=run.org_id)
            if command is None or command.id != control_request_id or command.payload:
                return
        elif control.clear(run_id, org_id=run.org_id, session=session) is None:
            return
        proto = session.get(ProtocolRow, run.protocol_id) if run.protocol_id else None
        protocol = ReviewProtocol.model_validate(proto.payload) if proto else None
        cfg = _resume_config_without_unconfirmed_web_search(session, run)
        if cfg.get("pubmed") and not settings.pubmed_ready:
            _block_pubmed_resume(
                session,
                run_id,
                resume_status=RunStatus.PAUSED,
            )
            return
        org = session.get(Org, run.org_id)
        assert org is not None
        action_id = str(cfg.get("cost_action_id") or "")
        if action_id:
            try:
                reactivate_ai_action(session, org, action_id)
            except EntitlementError as exc:
                session.rollback()
                run = session.get(Run, run_id)
                if run is not None and run.status == "paused":
                    session.add(
                        RunEvent(
                            org_id=run.org_id,
                            run_id=run.id,
                            stage="control",
                            event="resume_blocked",
                            payload={"reason": str(exc)},
                        )
                    )
                return
        pool = (
            _build_scoped_pool(
                session,
                org,
                action_id=action_id,
                resource_type="run",
                resource_id=run.id,
                model_id=str(cfg.get("model") or AUTO_ID),
                run_id=run.id,
            )
            if action_id
            else None
        )
        try:
            execute_run(
                session,
                run,
                corpus=corpus,
                pool=pool,
                approved_protocol=protocol,
                query_override=cfg.get("query"),
                live=bool(cfg.get("live", False)),
                pubmed=bool(cfg.get("pubmed")),
                screen=bool(cfg.get("screen", False)),
                paper_limit=int(cfg.get("paper_limit") or 0),
                screen_limit=int(cfg.get("screen_limit") or 0),
                acquire=bool(cfg.get("acquire", False)),
                full_text_screen=bool(cfg.get("full_text", False)),
                year_from=cfg.get("year_from"),
                year_to=cfg.get("year_to"),
                peer_reviewed_only=bool(cfg.get("peer_reviewed_only", False)),
                web_search=_confirmed_persisted_web_search(cfg),
                retrieval_limit=int(cfg.get("retrieval_limit", 100000)),
                exhaustive=bool(cfg.get("exhaustive", True)),
                canary_ids=list(cfg.get("canary_ids", []) or []),
                snowball=bool(cfg.get("snowball", False)),
                snowball_rounds=int(cfg.get("snowball_rounds", 2)),
                semantic=bool(cfg.get("semantic", False)),
                resume_from_checkpoint=True,
            )
            _record_living_refresh_completion(session, run)
        except CorpusNotSyncedError as exc:
            logging.getLogger(__name__).warning(
                "paused search run %s has no active corpus: %s", run_id, exc
            )
            run = _recover_failed_run(session, run_id, _CORPUS_UNAVAILABLE_MESSAGE)
            if action_id and run is not None:
                finish_ai_action(session, action_id, status="failed")
        except Exception:
            logging.getLogger(__name__).exception("paused search run %s failed", run_id)
            run = _recover_failed_run(session, run_id, _GENERIC_RUN_FAILURE)
            if action_id and run is not None:
                finish_ai_action(session, action_id, status="failed")
    _notify_run(run_id)

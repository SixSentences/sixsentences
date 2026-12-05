"""Review service: living routes (4 operations under /runs)."""

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.helpers import RunCreate, _create_run
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.entitlements import _http_402, _require_pubmed_runtime
from sixsentences_server.api.shared.runs import _final_decisions, _owned_run
from sixsentences_server.config import get_settings
from sixsentences_server.connectors.retractions import load_retracted_dois
from sixsentences_server.core import control
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    ClaimEvidenceRow,
    EvidenceClaimRow,
    Org,
    ProtocolRow,
    Run,
    RunEvent,
    SourceRecordRow,
    WorkRow,
    WriterDocumentRow,
    db_session,
)
from sixsentences_server.core.entitlements import EntitlementError, check_feature, plan_for_org
from sixsentences_server.core.models import ReviewProtocol, RunStatus
from sixsentences_server.core.state import is_terminal
from sixsentences_server.living.monitor import RetractionDelta, recheck_retractions

_DEFAULT_LIVING_WATCH_SOURCES = ("openalex", "citations", "retractions")


_LIVING_WATCH_SOURCES = frozenset((*_DEFAULT_LIVING_WATCH_SOURCES, "pubmed"))


def _default_living_watch_sources(config: dict[str, Any]) -> list[str]:
    """Preserve the baseline's explicitly enabled scholarly source arms."""

    sources = list(_DEFAULT_LIVING_WATCH_SOURCES)
    if config.get("pubmed"):
        sources.append("pubmed")
    return sources


def _supported_living_watch_sources(
    config: dict[str, Any],
    requested: object,
) -> list[str]:
    """Drop legacy decorative sources while preserving a useful monitor."""

    raw = requested if isinstance(requested, list) else []
    sources = [
        source
        for source in dict.fromkeys(str(item) for item in raw)
        if source in _LIVING_WATCH_SOURCES
    ]
    return sources or _default_living_watch_sources(config)


class LivingSettingsUpdate(BaseModel):
    enabled: bool = True
    cadence: str = Field(default="monthly", pattern="^(weekly|monthly|quarterly|manual)$")
    auto_screen: bool = True
    notify: bool = True
    watch_sources: list[str] = Field(
        default_factory=lambda: list(_DEFAULT_LIVING_WATCH_SOURCES),
        min_length=1,
        max_length=6,
    )


class LivingRefreshRequest(BaseModel):
    scope: str = Field(default="delta", pattern="^(delta|full)$")


class LivingToggle(BaseModel):
    enabled: bool = True


def build_router(ctx: AppContext) -> APIRouter:
    """Register the living routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/runs/{run_id}/living")
    def set_living(
        run_id: str, body: LivingToggle, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Mark a run as a living review (continuous monitoring — Scholar and above).
        Scheduled re-runs need the async worker; the on-demand recheck works now."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            if body.enabled:
                try:
                    check_feature(org, "living_reviews")
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
            config = dict(run.config or {})
            current = dict(config.get("living_monitor") or {})
            watch_sources = _supported_living_watch_sources(
                config,
                current.get("watch_sources") or _default_living_watch_sources(config),
            )
            monitor = {
                "cadence": current.get("cadence") or "monthly",
                "auto_screen": current.get("auto_screen", True),
                "notify": current.get("notify", True),
                "watch_sources": watch_sources,
                **{
                    key: value
                    for key, value in current.items()
                    if key in {"active_refresh_run", "last_checked_at", "last_refresh_run"}
                },
            }
            _require_pubmed_runtime(body.enabled and "pubmed" in monitor["watch_sources"])
            run.config = {
                **(run.config or {}),
                "living": body.enabled,
                "living_monitor": monitor,
            }
            return {"run_id": run.id, "living": body.enabled}

    @router.put("/runs/{run_id}/living/settings")
    def update_living_settings(
        run_id: str,
        body: LivingSettingsUpdate,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            if body.enabled:
                try:
                    check_feature(org, "living_reviews")
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
            config = dict(run.config or {})
            previous = dict(config.get("living_monitor") or {})
            sources_explicitly_set = "watch_sources" in body.model_fields_set
            requested_sources = (
                body.watch_sources
                if sources_explicitly_set
                else (previous.get("watch_sources") or _default_living_watch_sources(config))
            )
            sources = list(dict.fromkeys(requested_sources))
            if sources_explicitly_set and any(
                source not in _LIVING_WATCH_SOURCES for source in sources
            ):
                raise HTTPException(422, "unknown living-review source")
            sources = _supported_living_watch_sources(config, sources)
            _require_pubmed_runtime(body.enabled and "pubmed" in sources)
            monitor = {
                "cadence": body.cadence,
                "auto_screen": body.auto_screen,
                "notify": body.notify,
                "watch_sources": sources,
                **{
                    key: value
                    for key, value in previous.items()
                    if key in {"active_refresh_run", "last_checked_at", "last_refresh_run"}
                },
            }
            run.config = {
                **(run.config or {}),
                "living": body.enabled,
                "living_monitor": monitor,
            }
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run.id,
                    stage="living",
                    event="living_settings_updated",
                    payload={"enabled": body.enabled, **monitor},
                )
            )
            return {"run_id": run.id, "enabled": body.enabled, **monitor}

    @router.get("/runs/{run_id}/living")
    def get_living_workspace(
        run_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            config = dict(run.config or {})
            monitor = dict(config.get("living_monitor") or {})
            cadence = str(monitor.get("cadence") or "monthly")
            child_runs = [
                row
                for row in session.scalars(
                    select(Run)
                    .where(Run.org_id == ctx.org_id)
                    .order_by(Run.created_at.desc())
                    .limit(300)
                ).all()
                if (row.config or {}).get("parent_run") == run.public_id
            ]

            def snapshot(target: Run) -> tuple[set[str], set[str]]:
                identified = set(
                    session.scalars(
                        select(SourceRecordRow.work_id).where(
                            SourceRecordRow.run_id == target.id,
                            SourceRecordRow.org_id == ctx.org_id,
                        )
                    ).all()
                )
                final = _final_decisions(session, target.id, ctx.org_id)
                included = {
                    work_id for work_id, decision in final.items() if decision.verdict == "include"
                }
                return (identified, included)

            base_identified, base_included = snapshot(run)
            checks: list[dict[str, Any]] = []
            latest_added: set[str] = set()
            latest_removed: set[str] = set()
            latest_completed_refresh: Run | None = None
            for child in child_runs[:12]:
                child_identified, child_included = snapshot(child)
                child_completed = child.status == RunStatus.COMPLETED.value
                # Inclusion deltas are terminal evidence. An incomplete child
                # cannot make every baseline include appear removed.
                added_ids = child_included - base_included if child_completed else set()
                removed_ids = base_included - child_included if child_completed else set()
                if child_completed and latest_completed_refresh is None:
                    latest_completed_refresh = child
                    latest_added = added_ids
                    latest_removed = removed_ids
                work_ids = added_ids | removed_ids
                work_rows = {
                    work.id: work
                    for work in session.scalars(
                        select(WorkRow).where(WorkRow.id.in_(work_ids))
                    ).all()
                }
                checks.append(
                    {
                        "id": child.public_id,
                        "status": child.status,
                        "created_at": child.created_at.isoformat(),
                        "finished_at": child.finished_at.isoformat() if child.finished_at else None,
                        "identified": len(child_identified),
                        "new_records": len(child_identified - base_identified),
                        "added_includes": [
                            {
                                "work_id": work_id,
                                "title": work_rows[work_id].title
                                if work_id in work_rows
                                else work_id,
                                "year": work_rows[work_id].year if work_id in work_rows else None,
                            }
                            for work_id in sorted(added_ids)
                        ],
                        "removed_includes": [
                            {
                                "work_id": work_id,
                                "title": work_rows[work_id].title
                                if work_id in work_rows
                                else work_id,
                                "year": work_rows[work_id].year if work_id in work_rows else None,
                            }
                            for work_id in sorted(removed_ids)
                        ],
                    }
                )
            effective_watch_sources = _supported_living_watch_sources(
                config,
                monitor.get("watch_sources") or _default_living_watch_sources(config),
            )
            watched_sources = set(effective_watch_sources)
            retraction_delta = (
                recheck_retractions(
                    session,
                    run,
                    load_retracted_dois(get_settings().data_dir),
                )
                if "retractions" in watched_sources
                else RetractionDelta(
                    checked=0,
                    retracted_now=[],
                    newly_retracted=[],
                )
            )
            affected_ids = latest_removed | set(retraction_delta.newly_retracted)
            claims: list[EvidenceClaimRow] = []
            claim_links: list[ClaimEvidenceRow] = []
            writers: list[WriterDocumentRow] = []
            if run.project_id is not None:
                claims = list(
                    session.scalars(
                        select(EvidenceClaimRow).where(
                            EvidenceClaimRow.project_id == run.project_id,
                            EvidenceClaimRow.org_id == ctx.org_id,
                        )
                    ).all()
                )
                claim_ids = [claim.id for claim in claims]
                claim_links = (
                    list(
                        session.scalars(
                            select(ClaimEvidenceRow).where(
                                ClaimEvidenceRow.claim_id.in_(claim_ids),
                                ClaimEvidenceRow.org_id == ctx.org_id,
                            )
                        ).all()
                    )
                    if claim_ids
                    else []
                )
                writers = list(
                    session.scalars(
                        select(WriterDocumentRow).where(
                            WriterDocumentRow.project_id == run.project_id,
                            WriterDocumentRow.org_id == ctx.org_id,
                        )
                    ).all()
                )
            affected_claim_ids = {
                link.claim_id for link in claim_links if link.target_id in affected_ids
            }
            impacts = [
                {
                    "kind": "claim",
                    "id": claim.id,
                    "title": claim.text,
                    "reason": "A linked source changed status or left the included set.",
                    "severity": "critical",
                }
                for claim in claims
                if claim.id in affected_claim_ids
            ]
            if latest_added:
                impacts.extend(
                    {
                        "kind": "claim",
                        "id": claim.id,
                        "title": claim.text,
                        "reason": f"{len(latest_added)} new included work{('s' if len(latest_added) != 1 else '')} may change this conclusion.",
                        "severity": "review",
                    }
                    for claim in claims
                    if claim.id not in affected_claim_ids
                )
            impacted_writer_ids = {
                claim.writer_document_id
                for claim in claims
                if claim.id in affected_claim_ids and claim.writer_document_id
            }
            impacts.extend(
                {
                    "kind": "manuscript",
                    "id": writer.id,
                    "title": writer.title,
                    "reason": "This manuscript contains a claim affected by the evidence delta.",
                    "severity": "review",
                }
                for writer in writers
                if writer.id in impacted_writer_ids
            )
            last_checked_raw = monitor.get("last_checked_at")
            persisted_last_checked = (
                datetime.fromisoformat(str(last_checked_raw)) if last_checked_raw else None
            )
            completed_last_checked = (
                latest_completed_refresh.finished_at or latest_completed_refresh.created_at
                if latest_completed_refresh is not None
                else None
            )
            last_checked_candidates = [
                value
                for value in (persisted_last_checked, completed_last_checked)
                if value is not None
            ]
            last_checked = max(
                (
                    value if value.tzinfo else value.replace(tzinfo=UTC)
                    for value in last_checked_candidates
                ),
                default=None,
            )
            cadence_days = {"weekly": 7, "monthly": 30, "quarterly": 90, "manual": 0}
            next_check = (
                (
                    (last_checked if last_checked.tzinfo else last_checked.replace(tzinfo=UTC))
                    + timedelta(days=cadence_days[cadence])
                ).isoformat()
                if last_checked and cadence != "manual"
                else None
            )
            return {
                "run_id": run.id,
                "enabled": bool(config.get("living")),
                "cadence": cadence,
                "auto_screen": bool(monitor.get("auto_screen", True)),
                "notify": bool(monitor.get("notify", True)),
                "watch_sources": effective_watch_sources,
                "last_checked_at": last_checked.isoformat() if last_checked else None,
                "next_check_at": next_check,
                "baseline": {
                    "identified": len(base_identified),
                    "included": len(base_included),
                    "claims": len(claims),
                    "manuscripts": len(writers),
                },
                "checks": checks,
                "impacts": impacts,
                "retractions": retraction_delta.model_dump(),
            }

    @router.post("/runs/{run_id}/living/refresh", status_code=202)
    def start_living_refresh(
        run_id: str,
        body: LivingRefreshRequest,
        background: BackgroundTasks,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Start a versioned follow-up search; its delta remains tied to the baseline."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            locked_run = control.lock_run(session, run.id, org_id=ctx.org_id)
            if locked_run is None:
                raise HTTPException(404, "run not found")
            run = locked_run
            if run.status != "completed":
                raise HTTPException(409, "the baseline run must be completed first")
            org = session.get(Org, ctx.org_id)
            assert org is not None
            try:
                check_feature(org, "living_reviews")
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            config = dict(run.config or {})
            if not config.get("living"):
                raise HTTPException(409, "enable living research first")
            project_id = run.project_id
            baseline_public_id = run.public_id
            question = run.question
            baseline_used_web_search = bool(config.get("web_search"))
            if run.protocol_id is None:
                raise HTTPException(409, "the baseline run has no frozen protocol")
            protocol_row = session.get(ProtocolRow, run.protocol_id)
            if protocol_row is None or protocol_row.org_id != ctx.org_id:
                raise HTTPException(409, "the baseline run has no frozen protocol")
            baseline_protocol = ReviewProtocol.model_validate(protocol_row.payload)
            monitor = dict(config.get("living_monitor") or {})
            active_refresh_public_id = str(monitor.get("active_refresh_run") or "")
            if active_refresh_public_id:
                active_refresh = session.scalar(
                    select(Run).where(
                        Run.public_id == active_refresh_public_id,
                        Run.org_id == ctx.org_id,
                    )
                )
                if active_refresh is not None and not is_terminal(active_refresh.status):
                    return {
                        "id": active_refresh.id,
                        "public_id": active_refresh.public_id,
                        "status": active_refresh.status,
                        "gated": False,
                        "plan": plan_for_org(org).name,
                        "baseline_run": run.public_id,
                        "scope": str(
                            (active_refresh.config or {}).get("living_refresh_scope") or body.scope
                        ),
                        "deduplicated": True,
                    }
            watched_sources = set(
                _supported_living_watch_sources(
                    config,
                    monitor.get("watch_sources") or _default_living_watch_sources(config),
                )
            )
            refresh_uses_openalex = "openalex" in watched_sources
            refresh_uses_pubmed = "pubmed" in watched_sources
            refresh_auto_screen = bool(monitor.get("auto_screen", True))
            refresh_uses_citations = "citations" in watched_sources and refresh_auto_screen
            _require_pubmed_runtime(refresh_uses_pubmed)
            refresh = RunCreate(
                question=question,
                mode="search",
                model=str(config.get("model") or "auto"),
                query=baseline_protocol.query_string,
                live=refresh_uses_openalex,
                pubmed=refresh_uses_pubmed,
                screen=refresh_auto_screen,
                review_method=str(config.get("review_method") or "prisma"),
                paper_limit=int(config.get("paper_limit") or config.get("screen_limit") or 0),
                screen_limit=int(config.get("screen_limit") or 0),
                acquire=bool(config.get("acquire")),
                full_text=bool(config.get("full_text")),
                year_from=config.get("year_from"),
                year_to=config.get("year_to"),
                peer_reviewed_only=bool(config.get("peer_reviewed_only")),
                # Unattended refreshes inherit no public web-search confirmation.
                web_search=False,
                snowball=refresh_uses_citations,
                semantic=bool(config.get("semantic")) and refresh_uses_openalex,
                retrieval_limit=int(config.get("retrieval_limit") or 100000),
                exhaustive=(
                    bool(config.get("exhaustive", True)) if body.scope == "full" else False
                ),
                canary_ids=list(config.get("canary_ids") or []),
                gate_protocol=False,
                parent_run_id=baseline_public_id,
            )
            created = _create_run(
                project_id,
                refresh,
                background,
                ctx,
                frozen_protocol=baseline_protocol,
                transaction_session=session,
            )
            refresh_run = _owned_run(session, str(created["public_id"]), ctx)
            refresh_run.config = {
                **dict(refresh_run.config or {}),
                "living_refresh_baseline": baseline_public_id,
                "living_refresh_scope": body.scope,
                **({"living_refresh_web_search_skipped": True} if baseline_used_web_search else {}),
            }
            monitor["active_refresh_run"] = created["public_id"]
            run.config = {**(run.config or {}), "living_monitor": monitor}
            session.add(
                RunEvent(
                    org_id=run.org_id,
                    run_id=run.id,
                    stage="living",
                    event="living_refresh_started",
                    payload={
                        "refresh_run": created["public_id"],
                        "scope": body.scope,
                        "auto_screen": refresh_auto_screen,
                        "openalex": refresh_uses_openalex,
                        "pubmed": refresh_uses_pubmed,
                        "citations": refresh_uses_citations,
                        "web_search": "requires_fresh_confirmation"
                        if baseline_used_web_search
                        else "not_requested",
                    },
                )
            )
            return {
                **created,
                "baseline_run": baseline_public_id,
                "scope": body.scope,
                "deduplicated": False,
            }

    return router

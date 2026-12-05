"""Review service: screening routes (8 operations under /runs)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.review.helpers import _public_reviewer, _public_synthesis_method
from sixsentences_server.api.shared.auth import require_auth
from sixsentences_server.api.shared.runs import _final_decisions, _owned_run, _public_review_reason
from sixsentences_server.config import get_settings
from sixsentences_server.connectors.openalex import OpenAlexClient
from sixsentences_server.connectors.retractions import load_retracted_dois
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import (
    DocumentRow,
    ExtractionRow,
    ProtocolRow,
    RiskOfBiasRow,
    Run,
    RunEvent,
    ScreeningDecisionRow,
    SourceRecordRow,
    WorkRow,
    db_session,
)
from sixsentences_server.core.models import ReviewProtocol, Verdict
from sixsentences_server.corpus.duckdb_store import DuckDBCorpus
from sixsentences_server.pipeline.probe import probe_run
from sixsentences_server.ranking.scorer import rank_works
from sixsentences_server.reporting.exports import works_for_run
from sixsentences_server.screening.calibration import SeedLabel, calibrate_against_seeds
from sixsentences_server.screening.evidence import (
    EvidenceState,
    evidence_counts,
    evidence_state,
    select_final_work_ids,
)
from sixsentences_server.screening.evidence import decision_stage as canonical_decision_stage


class ProbeRequest(BaseModel):
    """One paper to trace through a run: a DOI, an OpenAlex id, or a title."""

    query: str = Field(min_length=3, max_length=500)


class HumanDecision(BaseModel):
    work_id: str
    verdict: str
    reason: str = ""


class ScreeningQueueItem(BaseModel):
    work_id: str
    title: str | None
    stage: str
    model_reason: str
    evidence: str | None
    reviewer: str


class ScreeningQueuePage(BaseModel):
    items: list[ScreeningQueueItem]
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)


class SeedLabelIn(BaseModel):
    work_id: str
    included: bool


def _decision_stage(reviewer: str) -> str:
    return canonical_decision_stage(reviewer)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the screening routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/runs/{run_id}/review-health")
    def get_review_health(run_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        """A methodological readiness cockpit, not a cosmetic completion score.

        Each check is reconstructed from the run ledger and links the reviewer
        to the next concrete action. Missing work stays visible instead of being
        silently treated as complete.
        """
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            protocol = session.get(ProtocolRow, run.protocol_id) if run.protocol_id else None
            sources = set(
                session.scalars(
                    select(SourceRecordRow.source).where(
                        SourceRecordRow.run_id == run.id,
                        SourceRecordRow.org_id == ctx.org_id,
                    )
                ).all()
            )
            decisions = session.scalars(
                select(ScreeningDecisionRow).where(
                    ScreeningDecisionRow.run_id == run.id,
                    ScreeningDecisionRow.org_id == ctx.org_id,
                )
            ).all()
            final = _final_decisions(session, run.id, ctx.org_id)
            included_ids = {
                work_id for work_id, row in final.items() if row.verdict == Verdict.INCLUDE
            }
            human_reviewers: dict[str, set[str]] = {}
            for row in decisions:
                if row.reviewer.startswith("human:"):
                    human_reviewers.setdefault(row.work_id, set()).add(row.reviewer)
            dual_count = sum(
                1 for work_id in final if len(human_reviewers.get(work_id, set())) >= 2
            )
            documents = session.scalars(
                select(DocumentRow).where(
                    DocumentRow.run_id == run.id, DocumentRow.org_id == ctx.org_id
                )
            ).all()
            retrieved_ids = {row.work_id for row in documents if row.status == "retrieved"}
            extractions = session.scalars(
                select(ExtractionRow).where(
                    ExtractionRow.run_id == run.id, ExtractionRow.org_id == ctx.org_id
                )
            ).all()
            extracted_ids = {row.work_id for row in extractions if row.status == "done"}
            bias_rows = (
                session.scalars(
                    select(RiskOfBiasRow).where(
                        RiskOfBiasRow.org_id == ctx.org_id,
                        RiskOfBiasRow.project_id == run.project_id,
                        RiskOfBiasRow.status == "final",
                    )
                ).all()
                if run.project_id is not None
                else []
            )
            config = dict(run.config or {})
            restrictions = any(
                config.get(key) for key in ("year_from", "year_to", "peer_reviewed_only")
            )
            canaries = list(config.get("canary_ids") or [])
            checks = [
                {
                    "id": "protocol",
                    "label": "Protocol frozen",
                    "status": "ready" if protocol else "action",
                    "detail": "Eligibility and outcomes are versioned before screening."
                    if protocol
                    else "Freeze eligibility, outcomes and analysis choices before continuing.",
                    "action": "Protocol",
                },
                {
                    "id": "sources",
                    "label": "Source breadth",
                    "status": "ready" if len(sources) >= 2 else "warning",
                    "detail": f"{len(sources)} auditable search source(s) recorded.",
                    "action": "Methods",
                },
                {
                    "id": "recall",
                    "label": "Recall pressure test",
                    "status": "ready" if canaries else "warning",
                    "detail": f"{len(canaries)} known must-hit work(s) configured."
                    if canaries
                    else "Add known must-hit studies to test whether the strategy misses essentials.",
                    "action": "Search strategy",
                },
                {
                    "id": "limits",
                    "label": "Limits justified",
                    "status": "warning" if restrictions else "ready",
                    "detail": "Date or publication-type limits need an explicit rationale."
                    if restrictions
                    else "No date or publication-type restriction narrows identification.",
                    "action": "Methods",
                },
                {
                    "id": "screening",
                    "label": "Independent screening",
                    "status": "ready" if final and dual_count == len(final) else "warning",
                    "detail": f"{dual_count} of {len(final)} final decisions have two human reviewers.",
                    "action": "Review queue",
                },
                {
                    "id": "full_text",
                    "label": "Full text available",
                    "status": "ready"
                    if included_ids and included_ids <= retrieved_ids
                    else "warning",
                    "detail": f"{len(included_ids & retrieved_ids)} of {len(included_ids)} included reports retrieved.",
                    "action": "Library",
                },
                {
                    "id": "extraction",
                    "label": "Outcome extraction",
                    "status": "ready"
                    if included_ids and included_ids <= extracted_ids
                    else "warning",
                    "detail": f"{len(included_ids & extracted_ids)} of {len(included_ids)} included studies extracted. Independent verification is still required.",
                    "action": "Evidence",
                },
                {
                    "id": "bias",
                    "label": "Risk of bias",
                    "status": "ready" if bias_rows else "action",
                    "detail": f"{len(bias_rows)} final structured appraisal(s) recorded."
                    if bias_rows
                    else "No structured risk-of-bias judgment is recorded yet. Add one before synthesis.",
                    "action": "Evidence",
                },
            ]
            ready = sum(item["status"] == "ready" for item in checks)
            return {
                "score": round(ready / len(checks) * 100),
                "ready": ready,
                "total": len(checks),
                "checks": checks,
                "next_actions": [item for item in checks if item["status"] != "ready"][:4],
                "note": "Readiness supports review judgment; it does not certify validity.",
            }

    @router.get("/runs/{run_id}/works")
    def get_run_works(
        run_id: str,
        included_only: bool = False,
        verdict: str = "all",
        limit: int = 100,
        offset: int = 0,
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """The run's works as ranked JSON — decomposed score signals (never a
        black-box number) plus the effective screening verdict per work. This is
        the browsable results view; the citation formats stay under /export."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            verdict_filter = "include" if included_only else verdict.strip().lower()
            if verdict_filter not in {"all", "include", "exclude", "unsure"}:
                raise HTTPException(400, "verdict must be all, include, exclude or unsure")
            works = works_for_run(
                session, run.id, included_only=False, org_id=ctx.org_id, bounded=False
            )
            protocol: ReviewProtocol | None = None
            if run.protocol_id is not None:
                row = session.get(ProtocolRow, run.protocol_id)
                if row is not None:
                    protocol = ReviewProtocol.model_validate(row.payload)
            if protocol is None:
                protocol = ReviewProtocol(question=run.question, query_string=run.question)
            retracted_dois = load_retracted_dois(get_settings().data_dir)
            retracted_ids = frozenset(
                w.id for w in works if (w.doi or "").lower() in retracted_dois
            )
            ranked = rank_works(works, protocol, retracted_ids=retracted_ids)
            persisted_ids = [
                str(work_id)
                for work_id in (run.config or {}).get("paper_selection_ids", [])
                if work_id
            ]
            final = _final_decisions(session, run.id, ctx.org_id)
            selected_ids: set[str] = set()
            if run.status == "completed":
                if persisted_ids or (run.config or {}).get("paper_selection_finalized"):
                    selected_ids = set(persisted_ids)
                else:
                    selected_ids = {
                        work.id for work in works_for_run(session, run.id, org_id=ctx.org_id)
                    }
                selected_ids.intersection_update(
                    item.work.id
                    for item in ranked
                    if evidence_state(final.get(item.work.id)) is not EvidenceState.EXCLUDE
                )
            globally_ranked = list(enumerate(ranked, start=1))
            if verdict_filter != "all":
                globally_ranked = [
                    (position, item)
                    for position, item in globally_ranked
                    if (decision := final.get(item.work.id)) is not None
                    and decision.verdict == verdict_filter
                ]
            page = (
                globally_ranked[offset : offset + limit] if limit > 0 else globally_ranked[offset:]
            )
            items: list[dict[str, Any]] = []
            for position, rw in page:
                decision = final.get(rw.work.id)
                items.append(
                    {
                        "rank": position,
                        "id": rw.work.id,
                        "title": rw.work.title,
                        "authors": rw.work.authors,
                        "year": rw.work.year,
                        "venue": rw.work.venue,
                        "doi": rw.work.doi,
                        "abstract": rw.work.abstract,
                        "cited_by_count": rw.work.cited_by_count,
                        "work_type": rw.work.work_type,
                        "oa_status": rw.work.oa_status,
                        "oa_url": rw.work.oa_url,
                        "pdf_url": rw.work.pdf_url,
                        "score": rw.score,
                        "signals": rw.signals.model_dump(),
                        "retracted": rw.retracted,
                        "explanation": rw.explanation,
                        "verdict": decision.verdict if decision else None,
                        "verdict_by": (
                            "human" if decision.reviewer.startswith("human:") else "model"
                        )
                        if decision
                        else None,
                        "verdict_reason": _public_review_reason(decision.reason)
                        if decision
                        else None,
                        "evidence_state": evidence_state(decision).value,
                        "selected": rw.work.id in selected_ids,
                    }
                )
            search_string = protocol.query_string if run.protocol_id is not None else None
            identified_total = int(
                session.scalar(
                    select(func.count(func.distinct(SourceRecordRow.work_id))).where(
                        SourceRecordRow.run_id == run.id,
                        SourceRecordRow.org_id == ctx.org_id,
                    )
                )
                or 0
            )
            configured_paper_limit = int(
                (run.config or {}).get("paper_limit") or (run.config or {}).get("screen_limit") or 0
            )
            all_counts = evidence_counts(final, identified_total=identified_total)
            result_ids = selected_ids
            result_decisions = {
                work_id: decision for work_id, decision in final.items() if work_id in result_ids
            }
            result_counts = evidence_counts(result_decisions, identified_total=len(result_ids))
            return {
                "total": len(globally_ranked),
                "identified_total": identified_total,
                "evidence_counts": all_counts,
                "result_evidence_counts": result_counts,
                "paper_limit": configured_paper_limit or None,
                "selected_total": len(result_ids),
                "works": items,
                "search_string": search_string,
                "search_synthesized_by": _public_synthesis_method(protocol.synthesized_by)
                if run.protocol_id is not None
                else None,
            }

    @router.get("/runs/{run_id}/diff")
    def run_diff(
        run_id: str, against: str, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Compare this run's identified and included sets against another
        (usually its parent version): what a refined query changed, and why
        that is defensible — documented search-strategy iteration."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            other = _owned_run(session, against, ctx)

            def snapshot(
                target: Run,
            ) -> tuple[set[str], dict[str, str], dict[str, WorkRow]]:
                pairs = session.execute(
                    select(SourceRecordRow.work_id, WorkRow)
                    .join(WorkRow, WorkRow.id == SourceRecordRow.work_id)
                    .where(SourceRecordRow.run_id == target.id)
                ).all()
                works = {work.id: work for _, work in pairs}
                final = _final_decisions(session, target.id, ctx.org_id)
                verdicts = {work_id: d.verdict for work_id, d in final.items()}
                return (set(works), verdicts, works)

            run_ids, run_verdicts, run_works = snapshot(run)
            other_ids, other_verdicts, other_works = snapshot(other)

            def brief(work_id: str, works: dict[str, WorkRow]) -> dict[str, Any]:
                work = works.get(work_id)
                return {
                    "work_id": work_id,
                    "title": work.title if work else work_id,
                    "year": work.year if work else None,
                }

            run_includes = {w for w, v in run_verdicts.items() if v == "include"}
            other_includes = {w for w, v in other_verdicts.items() if v == "include"}
            changed = [
                {
                    **brief(work_id, run_works),
                    "from": other_verdicts[work_id],
                    "to": run_verdicts[work_id],
                }
                for work_id in sorted(set(run_verdicts) & set(other_verdicts))
                if run_verdicts[work_id] != other_verdicts[work_id]
            ]

            def query_of(target: Run) -> str | None:
                if target.protocol_id is None:
                    return None
                row = session.get(ProtocolRow, target.protocol_id)
                return (row.payload or {}).get("query_string") if row else None

            return {
                "run": run.public_id,
                "against": other.public_id,
                "identified": {
                    "run": len(run_ids),
                    "against": len(other_ids),
                    "added": len(run_ids - other_ids),
                    "removed": len(other_ids - run_ids),
                },
                "added_includes": [
                    brief(w, run_works) for w in sorted(run_includes - other_includes)
                ],
                "removed_includes": [
                    brief(w, other_works) for w in sorted(other_includes - run_includes)
                ],
                "changed_verdicts": changed,
                "query": {"run": query_of(run), "against": query_of(other)},
            }

    @router.get("/runs/{run_id}/queue")
    def screening_queue(
        run_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=25, ge=1, le=100),
        ctx: AuthContext = Depends(require_auth),
    ) -> ScreeningQueuePage:
        """Return the current human-review queue.

        Only the latest automated decision for each work is considered. This
        prevents an older UNSURE verdict from resurfacing after a later,
        decisive screening pass. Human-reviewed works are removed immediately.
        The bounded response keeps large reviews responsive and makes the
        transport contract explicit for product and public API clients.
        """
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            latest_automated = (
                select(
                    ScreeningDecisionRow.work_id.label("work_id"),
                    func.max(ScreeningDecisionRow.id).label("decision_id"),
                )
                .where(
                    ScreeningDecisionRow.run_id == run.id,
                    ScreeningDecisionRow.org_id == ctx.org_id,
                    ~ScreeningDecisionRow.reviewer.like("human:%"),
                )
                .group_by(ScreeningDecisionRow.work_id)
                .subquery()
            )
            human_decided = select(ScreeningDecisionRow.work_id).where(
                ScreeningDecisionRow.run_id == run.id,
                ScreeningDecisionRow.org_id == ctx.org_id,
                ScreeningDecisionRow.reviewer.like("human:%"),
            )
            statement = (
                select(ScreeningDecisionRow, WorkRow.title)
                .join(
                    latest_automated,
                    ScreeningDecisionRow.id == latest_automated.c.decision_id,
                )
                .outerjoin(WorkRow, WorkRow.id == ScreeningDecisionRow.work_id)
                .where(
                    ScreeningDecisionRow.run_id == run.id,
                    ScreeningDecisionRow.org_id == ctx.org_id,
                    ScreeningDecisionRow.verdict == "unsure",
                    ScreeningDecisionRow.work_id.not_in(human_decided),
                )
                .order_by(ScreeningDecisionRow.id.asc())
            )
            total = int(session.scalar(select(func.count()).select_from(statement.subquery())) or 0)
            selected = statement.offset(offset).limit(limit)
            rows = session.execute(selected).all()
            queue: list[ScreeningQueueItem] = []
            for decision, title in rows:
                stage = (
                    "full_text" if decision.reviewer.startswith("fulltext:") else "title_abstract"
                )
                queue.append(
                    ScreeningQueueItem(
                        work_id=decision.work_id,
                        title=title,
                        stage=stage,
                        model_reason=_public_review_reason(decision.reason),
                        evidence=decision.quote,
                        reviewer=_public_reviewer(decision.reviewer),
                    )
                )
            return ScreeningQueuePage(items=queue, total=total, offset=offset, limit=limit)

    @router.post("/runs/{run_id}/decisions", status_code=201)
    def submit_decisions(
        run_id: str,
        decisions: list[HumanDecision],
        ctx: AuthContext = Depends(require_auth),
    ) -> dict[str, Any]:
        """Record human verdicts (they supersede the model's; append-only log)."""
        valid = {v.value for v in Verdict}
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            for decision in decisions:
                if decision.verdict not in valid:
                    raise HTTPException(400, f"invalid verdict {decision.verdict!r}")
                session.add(
                    ScreeningDecisionRow(
                        org_id=ctx.org_id,
                        run_id=run.id,
                        work_id=decision.work_id,
                        reviewer=f"human:{ctx.email}",
                        verdict=decision.verdict,
                        reason=decision.reason,
                    )
                )
            session.flush()
            configured_limit = int(
                (run.config or {}).get("paper_limit") or (run.config or {}).get("screen_limit") or 0
            )
            if configured_limit > 0:
                protocol: ReviewProtocol | None = None
                if run.protocol_id is not None:
                    protocol_row = session.get(ProtocolRow, run.protocol_id)
                    if protocol_row is not None:
                        protocol = ReviewProtocol.model_validate(protocol_row.payload)
                if protocol is None:
                    protocol = ReviewProtocol(question=run.question, query_string=run.question)
                works = works_for_run(session, run.id, org_id=ctx.org_id, bounded=False)
                retracted_dois = load_retracted_dois(get_settings().data_dir)
                retracted_ids = frozenset(
                    work.id
                    for work in works
                    if work.is_retracted or (work.doi or "").lower() in retracted_dois
                )
                ranked = rank_works(works, protocol, retracted_ids=retracted_ids)
                selected_ids = select_final_work_ids(
                    [item.work for item in ranked],
                    _final_decisions(session, run.id, ctx.org_id),
                    limit=configured_limit,
                )
                run.config = {
                    **dict(run.config or {}),
                    "paper_selection_ids": selected_ids,
                    "paper_selection_finalized": True,
                }
            session.add(
                RunEvent(
                    org_id=ctx.org_id,
                    run_id=run.id,
                    stage="screening_title_abstract",
                    event="human_decisions_recorded",
                    payload={"count": len(decisions), "by": ctx.email},
                )
            )
        return {"recorded": len(decisions)}

    @router.get("/runs/{run_id}/decisions")
    def get_decisions(
        run_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        """Effective screening decision per work: the human verdict when one
        exists (it supersedes the model), else the latest model pass (full-text
        over title/abstract). The audit-grade 'final reviewed set'."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            final = _final_decisions(session, run.id, ctx.org_id)
            return [
                {
                    "work_id": d.work_id,
                    "verdict": d.verdict,
                    "reason": _public_review_reason(d.reason),
                    "reviewer": _public_reviewer(d.reviewer),
                    "by": "human" if d.reviewer.startswith("human:") else "model",
                    "stage": _decision_stage(d.reviewer),
                }
                for d in final.values()
            ]

    @router.post("/runs/{run_id}/probe")
    def probe_paper(
        run_id: str, body: ProbeRequest, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Forensic trace of one paper through the run: identified, screened,
        why out, or why never found. Deterministic — the answer comes straight
        from the audit trail and searched scholarly sources, no LLM involved."""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            protocol = None
            if run.protocol_id is not None:
                proto_row = session.get(ProtocolRow, run.protocol_id)
                if proto_row is not None:
                    protocol = ReviewProtocol(**proto_row.payload)
            settings = get_settings()
            resolver = (
                OpenAlexClient(mailto=settings.openalex_mailto, api_key=settings.openalex_api_key)
                if settings.openalex_api_key
                else None
            )
            return probe_run(
                session,
                run,
                protocol,
                DuckDBCorpus(settings.corpus_dir),
                body.query,
                resolve_external=resolver,
            )

    @router.post("/runs/{run_id}/calibration")
    def calibrate_screen(
        run_id: str, seeds: list[SeedLabelIn], ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Calibrate the screener against human seed labels (ASReview pattern):
        does it clear the target recall on works you have hand-labelled?"""
        with db_session() as session:
            run = _owned_run(session, run_id, ctx)
            rows = session.scalars(
                select(ScreeningDecisionRow)
                .where(
                    ScreeningDecisionRow.run_id == run.id,
                    ScreeningDecisionRow.org_id == ctx.org_id,
                    ScreeningDecisionRow.reviewer.not_like("human:%"),
                )
                .order_by(ScreeningDecisionRow.id)
            ).all()
            model_verdicts = {d.work_id: d.verdict for d in rows}
            report = calibrate_against_seeds(
                model_verdicts,
                [SeedLabel(s.work_id, s.included) for s in seeds],
                target_recall=get_settings().target_recall,
            )
            return report.model_dump()

    return router

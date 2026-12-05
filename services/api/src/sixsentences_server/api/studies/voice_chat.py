"""Studies service: voice chat routes (5 operations under /voice)."""

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import Field
from sqlalchemy import select

from sixsentences_server.agent.actions import bind_workspace_actions
from sixsentences_server.agent.events import emit_agent_event, safe_event_value
from sixsentences_server.agent.ledger import (
    agent_turn_action_id,
    current_agent_turn_row_id,
    fence_agent_turn,
)
from sixsentences_server.agent.runtime import review_execution_results
from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.agent_turns import (
    SpecialistTurnRequest,
    _begin_specialist_chat_start,
    _ensure_specialist_user_message,
    _is_specialist_terminal_receipt,
    _lock_specialist_chat_resource,
    _persist_specialist_terminal_receipts_for_history,
    _reset_specialist_chat,
    _specialist_chat_sse,
    _specialist_chat_sync,
    _specialist_history_message_visible,
    _specialist_message_belongs_to_turn,
)
from sixsentences_server.api.shared.auth import require_auth, require_session
from sixsentences_server.api.shared.entitlements import _http_402, _require_capability
from sixsentences_server.api.shared.http import _last_sse_event_id
from sixsentences_server.api.shared.models import _resolve_chat_model_for, _scoped_action_pool
from sixsentences_server.api.studies.helpers import (
    _ensure_voice_study_mutable,
    _owned_voice_study,
    _owned_voice_study_for_ai,
    _plan_max_live_session_minutes,
    _require_valid_voice_study_limits,
    _voice_study_json,
)
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.context_history import load_context_rows
from sixsentences_server.core.db import (
    Org,
    VoiceSessionRow,
    VoiceStudyMessageRow,
    VoiceStudyRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    charge_credits,
    check_can_ask,
    plan_for_org,
    question_cost,
)
from sixsentences_server.core.plans import Capability
from sixsentences_server.core.study_participation import (
    invalidate_voice_study_approval as _invalidate_voice_study_approval,
)
from sixsentences_server.core.study_participation import (
    voice_study_assessed_scope as _voice_study_assessed_scope,
)
from sixsentences_server.core.study_participation import (
    voice_study_scope_fingerprint as _voice_study_scope_fingerprint,
)
from sixsentences_server.llm.base import LLMConfigError
from sixsentences_server.llm.models import ai_unavailable_message
from sixsentences_server.voice.agent import run_study_agent
from sixsentences_server.voice.service import LIVE_SESSION_MIN_MINUTES


class VoiceStudyChatCreate(SpecialistTurnRequest):
    question: str = Field(min_length=2, max_length=4000)
    model: str = Field(default="auto", max_length=60)
    auto_apply: bool = True


def _describe_voice_action(action: dict[str, Any]) -> str:
    operation = str(action.get("operation") or "")
    if operation == "set_guide":
        return f"Replace guide: {len(action.get('sections') or [])} topics"
    if operation == "set_persona":
        changes = dict(action.get("changes") or {})
        pretty = {
            "patience_ms": lambda value: f"patience {value} ms",
            "max_session_minutes": lambda value: f"cap {value} min",
            "budget_minutes": lambda value: f"budget {value} min",
        }
        parts = [
            pretty.get(key, lambda v, k=key: f"{k.replace('_', ' ')} {v}")(value)
            for key, value in changes.items()
        ]
        return "Interviewer: " + ", ".join(parts)
    if operation == "set_consent":
        return "Update participant-facing texts"
    if operation == "rename":
        return f"Rename to “{action.get('title', '')}”"
    return operation


def _voice_action_changes(
    action: dict[str, Any],
    *,
    before_sections: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Expose only concrete guide differences in the agent timeline."""
    operation = str(action.get("operation") or "")
    if operation != "set_guide":
        return [{"operation": operation, "label": _describe_voice_action(action)}]
    sections = [dict(section) for section in action.get("sections") or []]
    previous = [dict(section) for section in before_sections] if before_sections is not None else []
    changes: list[dict[str, Any]] = []
    for offset in range(max(len(previous), len(sections))):
        before = previous[offset] if offset < len(previous) else None
        after = sections[offset] if offset < len(sections) else None
        if before == after:
            continue
        if before is None:
            change_operation = "add_guide_topic"
            prefix = "Added"
        elif after is None:
            change_operation = "remove_guide_topic"
            prefix = "Removed"
        else:
            change_operation = "update_guide_topic"
            prefix = "Updated"
        visible = after or before or {}
        changes.append(
            {
                "operation": change_operation,
                "label": f"{prefix} topic {offset + 1}: {str(visible.get('title') or 'Untitled')}",
                "detail": "\n".join(
                    part
                    for part in (
                        str(visible.get("question") or "").strip(),
                        "Probes: " + " · ".join(str(item) for item in visible.get("probes") or [])
                        if visible.get("probes")
                        else "",
                    )
                    if part
                ),
                "input": {"operation": change_operation, "index": offset},
                "before": before,
                "after": after,
            }
        )
    return changes


def _apply_study_actions(
    row: VoiceStudyRow, actions: list[dict[str, Any]], *, session_cap_minutes: int
) -> list[dict[str, Any]]:
    """Land validated designer actions through the editor's own rules."""
    assessed_scope_before = _voice_study_assessed_scope(row)
    results: list[dict[str, Any]] = []
    total_actions = len(actions)
    for action_index, action in enumerate(actions, start=1):
        operation = str(action.get("operation") or "")
        before_state: Any = None
        after_state: Any = None
        emit_agent_event(
            "tool.started",
            tool=f"interview_study.{operation or 'apply_change'}",
            label=str(action.get("label") or operation.replace("_", " ").title()),
            detail="Applying this validated change to the open interview study.",
            input=safe_event_value(action),
            index=action_index,
            total=total_actions,
        )
        before_count = len(results)
        if operation == "set_guide":
            before_state = dict(row.guide or {})
            normalized = {"sections": action["sections"]}
            if normalized != dict(row.guide or {}):
                row.guide = normalized
                row.guide_version += 1
            after_state = dict(row.guide or {})
            results.extend(
                {**change, "applied": True}
                for change in _voice_action_changes(
                    action,
                    before_sections=list(before_state.get("sections") or []),
                )
            )
            results.append(
                {
                    "operation": operation,
                    "applied": True,
                    "label": f"Guide replaced: {len(normalized['sections'])} topics (v{row.guide_version})",
                    "detail": "All topics were validated and written in the displayed order.",
                    "timeline_hidden": True,
                }
            )
        elif operation == "set_persona":
            before_state = {
                "tone": row.tone,
                "voice": row.voice,
                "language": row.language,
                "mode": row.mode,
                "patience_ms": row.patience_ms,
                "max_session_minutes": row.max_session_minutes,
                "retention": row.retention,
                "budget_minutes": row.budget_minutes,
            }
            changes = dict(action.get("changes") or {})
            applied: list[str] = []
            if "tone" in changes:
                row.tone = changes["tone"]
                applied.append(f"tone {changes['tone']}")
            if "voice" in changes:
                row.voice = changes["voice"]
                applied.append(f"voice {changes['voice']}")
            if "language" in changes:
                row.language = changes["language"]
                applied.append(f"language {changes['language']}")
            if "mode" in changes:
                row.mode = changes["mode"]
                applied.append(f"mode {changes['mode']}")
            if "patience_ms" in changes:
                row.patience_ms = min(3000, max(600, changes["patience_ms"]))
                applied.append(f"patience {row.patience_ms} ms")
            next_max_session_minutes = row.max_session_minutes
            if "max_session_minutes" in changes:
                next_max_session_minutes = min(
                    session_cap_minutes,
                    max(LIVE_SESSION_MIN_MINUTES, changes["max_session_minutes"]),
                )
                applied.append(f"cap {next_max_session_minutes} min")
            if "retention" in changes:
                row.retention = changes["retention"]
                applied.append(
                    "recording kept" if changes["retention"] == "keep" else "transcript only"
                )
            next_budget_minutes = row.budget_minutes
            if "budget_minutes" in changes:
                next_budget_minutes = min(
                    6000, max(LIVE_SESSION_MIN_MINUTES, changes["budget_minutes"])
                )
            budget_was_aligned = next_budget_minutes < next_max_session_minutes
            if budget_was_aligned:
                next_budget_minutes = next_max_session_minutes
            row.max_session_minutes = next_max_session_minutes
            row.budget_minutes = next_budget_minutes
            if "budget_minutes" in changes or budget_was_aligned:
                budget_label = f"budget {row.budget_minutes} min"
                if budget_was_aligned:
                    budget_label += " (matched to session cap)"
                applied.append(budget_label)
            _require_valid_voice_study_limits(
                max_session_minutes=row.max_session_minutes,
                budget_minutes=row.budget_minutes,
            )
            results.append(
                {
                    "operation": operation,
                    "applied": bool(applied),
                    "label": "Interviewer updated: " + ", ".join(applied)
                    if applied
                    else "No valid interviewer change",
                }
            )
            after_state = {
                "tone": row.tone,
                "voice": row.voice,
                "language": row.language,
                "mode": row.mode,
                "patience_ms": row.patience_ms,
                "max_session_minutes": row.max_session_minutes,
                "retention": row.retention,
                "budget_minutes": row.budget_minutes,
            }
        elif operation == "set_consent":
            before_state = {
                "consent_text": row.consent_text,
                "contact_line": row.contact_line,
            }
            changes = dict(action.get("changes") or {})
            if "consent_text" in changes:
                row.consent_text = changes["consent_text"][:4000]
            if "contact_line" in changes:
                row.contact_line = changes["contact_line"][:240]
            results.append(
                {
                    "operation": operation,
                    "applied": True,
                    "label": "Participant-facing texts updated",
                }
            )
            after_state = {
                "consent_text": row.consent_text,
                "contact_line": row.contact_line,
            }
        elif operation == "rename":
            before_state = {"title": row.title}
            row.title = action["title"]
            after_state = {"title": row.title}
            results.append(
                {
                    "operation": operation,
                    "applied": True,
                    "label": f"Renamed to “{row.title}”",
                }
            )
        action_results = results[before_count:]
        action_applied = any(result.get("applied") for result in action_results)
        emit_agent_event(
            "tool.completed" if action_applied else "tool.failed",
            tool=f"interview_study.{operation or 'apply_change'}",
            label=str(action_results[-1].get("label"))
            if action_results
            else "No valid interview-study change",
            detail="The open interview study was updated."
            if action_applied
            else "The requested change did not pass the study editor rules.",
            output=safe_event_value(action_results),
            before=safe_event_value(before_state),
            after=safe_event_value(after_state),
            applied=action_applied,
            index=action_index,
            total=total_actions,
            result_count=len(action_results),
        )
    if assessed_scope_before != _voice_study_assessed_scope(row):
        _invalidate_voice_study_approval(row)
    return results


def voice_study_chat(
    study_id: str,
    body: VoiceStudyChatCreate,
    ctx: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    """The study designer agent: it drafts and edits the guide, persona
    and consent through the same validated rules as the manual editor,
    so it can never do anything the researcher could not."""
    if current_agent_turn_row_id() is None:
        return _specialist_chat_sync(
            kind="interview-study",
            resource_id=study_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            worker=lambda: voice_study_chat(study_id, body, ctx),
            authorize=lambda session: _owned_voice_study_for_ai(session, study_id, ctx),
        )
    with db_session() as session:
        _begin_specialist_chat_start(session)
        chat_model = _resolve_chat_model_for(session, ctx, body.model)
        row = _owned_voice_study_for_ai(session, study_id, ctx)
        _lock_specialist_chat_resource(session, row)
        if body.auto_apply:
            _ensure_voice_study_mutable(session, row)
        org = session.get(Org, ctx.org_id)
        assert org is not None
        try:
            plan = check_can_ask(
                session,
                org,
                multiplier=chat_model.multiplier,
                input_chars=len(body.question),
                context_size=None,
            )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        study_base_credits = question_cost(
            chat_model.multiplier,
            plan=plan,
            input_chars=len(body.question),
            context_size=None,
        )
        session_rows = session.scalars(
            select(VoiceSessionRow)
            .where(VoiceSessionRow.study_id == row.id)
            .order_by(VoiceSessionRow.id.desc())
            .limit(5)
        ).all()
        history = load_context_rows(
            session,
            VoiceStudyMessageRow,
            resource_column=VoiceStudyMessageRow.study_id,
            resource_id=row.id,
            org_id=row.org_id,
            current_request=body.question,
        )
        requested_study_scope = _voice_study_scope_fingerprint(row)
        try:
            with _scoped_action_pool(
                session,
                org,
                action="voice_study_chat",
                resource_type="voice_study",
                resource_id=row.id,
                model_id=chat_model.id,
                action_id=agent_turn_action_id(ctx.org_id, body.turn_id),
                reserve_credits=study_base_credits,
                settle_reserved_credits=False,
            ) as pool:
                turn = run_study_agent(
                    pool,
                    request=body.question,
                    study={
                        "title": row.title,
                        "language": row.language,
                        "tone": row.tone,
                        "voice": row.voice,
                        "patience_ms": row.patience_ms,
                        "max_session_minutes": row.max_session_minutes,
                        "retention": row.retention,
                        "budget_minutes": row.budget_minutes,
                        "consent_text": row.consent_text,
                        "contact_line": row.contact_line,
                        "guide_version": row.guide_version,
                        "guide": dict(row.guide or {}),
                        "recent_sessions": [
                            {
                                "participant": item.participant_label,
                                "status": item.status,
                                "minutes": round(item.duration_ms / 60000, 1),
                            }
                            for item in session_rows
                        ],
                    },
                    history=[
                        {"role": message.role, "content": message.content}
                        for message in reversed(history)
                        if not _is_specialist_terminal_receipt(message)
                        and (not _specialist_message_belongs_to_turn(message, body.turn_id))
                    ],
                    language=ctx.language,
                    assistant_preferences=ctx.assistant_preferences,
                )
        except EntitlementError as exc:
            raise _http_402(exc) from exc
        except LLMConfigError as exc:
            raise HTTPException(503, ai_unavailable_message()) from exc
        proposals: list[dict[str, Any]] = []
        if body.auto_apply:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = _owned_voice_study_for_ai(session, study_id, ctx, for_update=True)
            fence_agent_turn(session)
            _ensure_voice_study_mutable(session, row)
            if _voice_study_scope_fingerprint(row) != requested_study_scope:
                raise HTTPException(
                    409,
                    "the study changed while the designer was working; review and retry",
                )
            org = session.scalar(
                select(Org).where(Org.id == ctx.org_id).execution_options(populate_existing=True)
            )
            assert org is not None
            plan = plan_for_org(org)
            results = _apply_study_actions(
                row,
                turn.actions,
                session_cap_minutes=_plan_max_live_session_minutes(plan),
            )
            assistant_payload: dict[str, Any] = {"actions": results}
        else:
            results = []
            proposals = [
                change
                for action in turn.actions
                for change in _voice_action_changes(
                    action,
                    before_sections=list(dict(row.guide or {}).get("sections") or []),
                )
            ]
            assistant_payload = (
                {
                    "proposals": proposals,
                    "proposed_actions": turn.actions,
                    "resolved": False,
                }
                if proposals
                else {"actions": []}
            )
            for index, proposal in enumerate(proposals, start=1):
                emit_agent_event(
                    "change.proposed",
                    tool="interview_study.propose_change",
                    operation=str(proposal.get("operation") or "guide_change"),
                    label=str(
                        proposal.get("label")
                        or proposal.get("text")
                        or "Prepared an interview-study change"
                    )[:500],
                    detail=str(proposal.get("detail") or "")[:2000],
                    input=safe_event_value(proposal),
                    applied=False,
                    index=index,
                    total=len(proposals),
                )
        execution_results = (
            results
            if body.auto_apply
            else [{**proposal, "applied": False, "staged": True} for proposal in proposals]
        )
        answer = turn.answer
        if execution_results:
            try:
                with _scoped_action_pool(
                    session,
                    org,
                    action="voice_study_chat_result_review",
                    resource_type="voice_study",
                    resource_id=row.id,
                    model_id=chat_model.id,
                    action_id=agent_turn_action_id(ctx.org_id, body.turn_id, "result_review"),
                ) as result_pool:
                    reviewed = review_execution_results(
                        result_pool,
                        workspace="interview_study",
                        request=body.question,
                        initial_answer=answer,
                        executed_results=execution_results,
                        language=ctx.language,
                    )
                answer = reviewed.answer
            except (EntitlementError, LLMConfigError):
                emit_agent_event(
                    "checkpoint.completed",
                    tool="interview_study.inspect_results",
                    label="Interview changes ready",
                    detail="The applied or staged interview changes are ready to review.",
                    output=safe_event_value(execution_results),
                    result_count=len(execution_results),
                )
        assistant_payload["workspace_actions"] = bind_workspace_actions(
            turn.workspace_actions,
            project_id=row.project_id,
            source_type="ai_interview",
            source_id=row.public_id,
            source_title=row.title,
            source_numeric_id=row.id,
        )
        fence_agent_turn(session)
        assistant = VoiceStudyMessageRow(
            org_id=ctx.org_id,
            study_id=row.id,
            role="assistant",
            content=answer,
            payload=assistant_payload,
        )
        _ensure_specialist_user_message(
            session,
            kind="interview-study",
            resource_id=row.public_id,
            org_id=ctx.org_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
        )
        session.add(assistant)
        charge_credits(
            session,
            org,
            action="question",
            credits=study_base_credits,
            model=chat_model.id,
        )
        session.flush()
        return {
            "answer": answer,
            "actions": results,
            "proposals": proposals,
            "workspace_actions": assistant_payload["workspace_actions"],
            "message_id": assistant.id,
            "study": _voice_study_json(row),
        }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the voice chat routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/voice/studies/{study_id}/chat")
    def voice_study_chat_history(
        study_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            row = _owned_voice_study(session, study_id, ctx)
            _persist_specialist_terminal_receipts_for_history(
                session,
                kind="interview-study",
                resource_id=study_id,
                org_id=ctx.org_id,
                user_id=ctx.user_id,
            )
            messages = session.scalars(
                select(VoiceStudyMessageRow)
                .where(VoiceStudyMessageRow.study_id == row.id)
                .order_by(VoiceStudyMessageRow.created_at, VoiceStudyMessageRow.id)
            ).all()
            return [
                {
                    "id": message.id,
                    "role": message.role,
                    "content": message.content,
                    "payload": message.payload,
                    "created_at": message.created_at.isoformat(),
                }
                for message in messages
                if _specialist_history_message_visible(message, user_id=ctx.user_id)
            ]

    @router.delete("/voice/studies/{study_id}/chat")
    def clear_voice_study_chat(
        study_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            study = _owned_voice_study(session, study_id, ctx)
            return _reset_specialist_chat(
                session,
                kind="interview-study",
                resource_id=study.public_id,
                resource=study,
                org_id=ctx.org_id,
            )

    router.post("/voice/studies/{study_id}/chat")(voice_study_chat)

    @router.post("/voice/studies/{study_id}/chat/stream")
    def voice_study_chat_stream(
        study_id: str,
        body: VoiceStudyChatCreate,
        request: Request,
        ctx: AuthContext = Depends(require_session),
    ) -> StreamingResponse:
        return _specialist_chat_sse(
            kind="interview-study",
            resource_id=study_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            last_event_id=_last_sse_event_id(request),
            worker=lambda: voice_study_chat(study_id, body, ctx),
            authorize=lambda session: _owned_voice_study_for_ai(session, study_id, ctx),
        )

    @router.post("/voice/studies/{study_id}/chat/{message_id}/apply")
    def apply_voice_study_proposal(
        study_id: str, message_id: int, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Land a staged designer proposal through the editor's own rules;
        a proposal resolves exactly once."""
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = _owned_voice_study(session, study_id, ctx, for_update=True)
            _require_capability(session, ctx, Capability.RESEARCH_STUDIO)
            _ensure_voice_study_mutable(session, row)
            org = session.get(Org, ctx.org_id)
            assert org is not None
            message = session.get(VoiceStudyMessageRow, message_id)
            if message is None or message.study_id != row.id or message.role != "assistant":
                raise HTTPException(404, "proposal not found")
            payload = dict(message.payload or {})
            actions = [dict(action) for action in payload.get("proposed_actions") or []]
            if not actions:
                raise HTTPException(404, "proposal not found")
            if payload.get("resolved"):
                raise HTTPException(409, "the proposal was already applied")
            results = _apply_study_actions(
                row,
                actions,
                session_cap_minutes=_plan_max_live_session_minutes(plan_for_org(org)),
            )
            payload["resolved"] = True
            payload["actions"] = results
            message.payload = payload
            session.flush()
            return {"actions": results, "study": _voice_study_json(row)}

    return router

"""Studies service: surveys routes (14 operations under /surveys)."""

import csv
import hashlib
import io
import json
import re
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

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
from sixsentences_server.api.shared.data import _dataset_json, _dataset_path, _dataset_version_path
from sixsentences_server.api.shared.entitlements import _http_402, _require_storage
from sixsentences_server.api.shared.http import _last_sse_event_id
from sixsentences_server.api.shared.models import _resolve_chat_model_for, _scoped_action_pool
from sixsentences_server.api.shared.studies import _owned_survey
from sixsentences_server.api.shared.writer import _owned_writer_doc
from sixsentences_server.api.studies.helpers import _require_survey_participant_information
from sixsentences_server.core.auth import AuthContext, hash_password
from sixsentences_server.core.context_history import load_context_rows
from sixsentences_server.core.db import (
    DatasetVersionRow,
    Org,
    Project,
    ResearchDatasetRow,
    SurveyMessageRow,
    SurveyResponseRow,
    SurveyRow,
    WriterSurveyContextRow,
    db_session,
)
from sixsentences_server.core.entitlements import (
    EntitlementError,
    charge_credits,
    check_can_ask,
    check_survey_questions,
    question_cost,
)
from sixsentences_server.core.study_participation import (
    ParticipantInformation,
    participant_information_gaps,
)
from sixsentences_server.llm.base import LLMConfigError
from sixsentences_server.llm.models import ai_unavailable_message
from sixsentences_server.research_data import parse_dataset
from sixsentences_server.surveys.service import (
    apply_survey_actions,
    normalize_questions,
    run_survey_agent,
    survey_summary,
)


class SurveyCreate(BaseModel):
    title: str = Field(min_length=2, max_length=240)
    description: str = Field(default="", max_length=4000)
    project_id: int | None = None
    questions: list[dict[str, Any]] = Field(default_factory=list, max_length=80)


class SurveyPatch(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=240)
    description: str | None = Field(default=None, max_length=4000)
    project_id: int | None = None
    status: str | None = Field(default=None, pattern="^(draft|live|closed)$")
    questions: list[dict[str, Any]] | None = Field(default=None, max_length=80)
    settings: dict[str, Any] | None = None
    participant_information: ParticipantInformation | None = None


class SurveyPasswordCreate(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class SurveyDatasetImport(BaseModel):
    writer_id: str | None = Field(default=None, max_length=40)


class SurveyChatCreate(SpecialistTurnRequest):
    question: str = Field(min_length=2, max_length=4000)
    model: str = Field(default="auto", max_length=60)
    auto_apply: bool = True


def _survey_json(
    session: Session, row: SurveyRow, *, include_responses: bool = False
) -> dict[str, Any]:
    responses = session.scalars(
        select(SurveyResponseRow)
        .where(SurveyResponseRow.survey_id == row.id)
        .order_by(SurveyResponseRow.id.desc())
    ).all()
    stored_settings = dict(row.settings or {})
    public_settings = {
        "collect_identity": bool(stored_settings.get("collect_identity")),
        "confirmation": str(stored_settings.get("confirmation") or "Thank you for taking part."),
        "password_protected": bool(stored_settings.get("password_hash")),
        "result_dataset_id": stored_settings.get("result_dataset_id"),
    }
    payload: dict[str, Any] = {
        "id": row.id,
        "public_id": row.public_id,
        "project_id": row.project_id,
        "title": row.title,
        "description": row.description,
        "status": row.status,
        "questions": list(row.questions or []),
        "settings": public_settings,
        "response_count": len(responses),
        "participant_information": dict(row.participant_information or {}),
        "participant_information_ready": not participant_information_gaps(
            row.participant_information
        ),
        "participant_information_gaps": participant_information_gaps(row.participant_information),
        "summary": survey_summary(
            list(row.questions or []),
            [{"answers": response.answers} for response in responses],
        ),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }
    if include_responses:
        payload["responses"] = [
            {
                "id": response.public_id,
                "answers": response.answers,
                "respondent_label": response.respondent_label,
                "submitted_at": response.submitted_at.isoformat(),
            }
            for response in responses[:2000]
        ]
    return payload


def _survey_csv_blob(row: SurveyRow, responses: list[SurveyResponseRow]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output)
    questions = list(row.questions or [])
    writer.writerow(
        [
            "response_id",
            "submitted_at",
            "respondent_label",
            *[question["title"] for question in questions],
        ]
    )
    for response in responses:
        writer.writerow(
            [
                response.public_id,
                response.submitted_at.isoformat(),
                response.respondent_label,
                *[
                    json.dumps(
                        response.answers.get(str(question["id"]), ""),
                        ensure_ascii=False,
                    )
                    if isinstance(response.answers.get(str(question["id"])), list)
                    else response.answers.get(str(question["id"]), "")
                    for question in questions
                ],
            ]
        )
    return output.getvalue().encode("utf-8")


def survey_chat(
    survey_id: str, body: SurveyChatCreate, ctx: AuthContext = Depends(require_auth)
) -> dict[str, Any]:
    if current_agent_turn_row_id() is None:
        return _specialist_chat_sync(
            kind="survey",
            resource_id=survey_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            worker=lambda: survey_chat(survey_id, body, ctx),
            authorize=lambda session: _owned_survey(session, survey_id, ctx),
        )
    with db_session() as session:
        _begin_specialist_chat_start(session)
        chat_model = _resolve_chat_model_for(session, ctx, body.model)
        row = _owned_survey(session, survey_id, ctx)
        _lock_specialist_chat_resource(session, row)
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
        survey_base_credits = question_cost(
            chat_model.multiplier,
            plan=plan,
            input_chars=len(body.question),
            context_size=None,
        )
        responses = session.scalars(
            select(SurveyResponseRow)
            .where(SurveyResponseRow.survey_id == row.id)
            .order_by(SurveyResponseRow.id)
            .limit(2000)
        ).all()
        history = load_context_rows(
            session,
            SurveyMessageRow,
            resource_column=SurveyMessageRow.survey_id,
            resource_id=row.id,
            org_id=row.org_id,
            current_request=body.question,
        )
        try:
            with _scoped_action_pool(
                session,
                org,
                action="survey_chat",
                resource_type="survey",
                resource_id=row.id,
                model_id=chat_model.id,
                action_id=agent_turn_action_id(ctx.org_id, body.turn_id),
                reserve_credits=survey_base_credits,
                settle_reserved_credits=False,
            ) as pool:
                turn = run_survey_agent(
                    pool,
                    request=body.question,
                    title=row.title,
                    description=row.description,
                    status=row.status,
                    questions=list(row.questions or []),
                    settings={
                        "collect_identity": bool((row.settings or {}).get("collect_identity")),
                        "confirmation": str(
                            (row.settings or {}).get("confirmation") or "Thank you for taking part."
                        ),
                        "password_protected": bool((row.settings or {}).get("password_hash")),
                    },
                    responses=[{"answers": response.answers} for response in responses],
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
        mutation = apply_survey_actions(
            title=row.title,
            description=row.description,
            questions=list(row.questions or []),
            settings=dict(row.settings or {}),
            actions=turn.actions,
            response_count=len(responses),
        )
        total_mutations = len(mutation.results)
        execution_results: list[dict[str, Any]] = []
        for index, result in enumerate(mutation.results, start=1):
            validated = bool(result.get("applied"))
            applied_now = validated and body.auto_apply
            staged_now = validated and (not body.auto_apply)
            visible_result = {
                **result,
                "applied": applied_now,
                "staged": staged_now,
            }
            execution_results.append(visible_result)
            emit_agent_event(
                "change.completed"
                if applied_now
                else "change.proposed"
                if staged_now
                else "tool.failed",
                tool="survey.apply_change",
                operation=str(result.get("operation") or "survey_change"),
                label=str(result.get("label") or "Update the survey"),
                detail=str(result.get("detail") or "")[:2000],
                input=safe_event_value(
                    turn.actions[index - 1]
                    if index - 1 < len(turn.actions)
                    else {"operation": result.get("operation")}
                ),
                output=safe_event_value(visible_result),
                before=safe_event_value(result.get("before")),
                after=safe_event_value(result.get("after")),
                applied=applied_now,
                index=index,
                total=total_mutations,
            )
        staged = mutation.changed and (not body.auto_apply)
        if mutation.changed and body.auto_apply:
            row.title = mutation.title
            row.description = mutation.description
            row.questions = mutation.questions
            row.settings = mutation.settings
            row.updated_at = datetime.now(UTC)
        failed_actions = [result for result in mutation.results if not result.get("applied")]
        answer = turn.answer
        if failed_actions and (not any(result.get("applied") for result in mutation.results)):
            answer += "\n\nI left the survey unchanged because the requested edit could not be applied safely."
        if execution_results:
            try:
                with _scoped_action_pool(
                    session,
                    org,
                    action="survey_chat_result_review",
                    resource_type="survey",
                    resource_id=row.id,
                    model_id=chat_model.id,
                    action_id=agent_turn_action_id(ctx.org_id, body.turn_id, "result_review"),
                ) as result_pool:
                    reviewed = review_execution_results(
                        result_pool,
                        workspace="survey",
                        request=body.question,
                        initial_answer=answer,
                        executed_results=execution_results,
                        language=ctx.language,
                    )
                answer = reviewed.answer
            except (EntitlementError, LLMConfigError):
                emit_agent_event(
                    "checkpoint.completed",
                    tool="survey.inspect_results",
                    label="Survey changes ready",
                    detail="The applied or staged survey changes are ready to review.",
                    output=safe_event_value(execution_results),
                    result_count=len(execution_results),
                )
        assistant_payload: dict[str, Any] = {
            "response_count": len(responses),
            "actions": mutation.results,
            "survey_updated": mutation.changed and (not staged),
            "workspace_actions": bind_workspace_actions(
                turn.workspace_actions,
                project_id=row.project_id,
                source_type="survey",
                source_id=row.public_id,
                source_title=row.title,
                source_numeric_id=row.id,
            ),
        }
        if staged:
            assistant_payload["proposed_actions"] = turn.actions
            assistant_payload["proposal_status"] = "pending"
        fence_agent_turn(session)
        assistant_message = SurveyMessageRow(
            org_id=ctx.org_id,
            survey_id=row.id,
            role="assistant",
            content=answer,
            payload=assistant_payload,
        )
        _ensure_specialist_user_message(
            session,
            kind="survey",
            resource_id=row.public_id,
            org_id=ctx.org_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
        )
        session.add(assistant_message)
        charge_credits(
            session,
            org,
            action="question",
            credits=survey_base_credits,
            model=chat_model.id,
        )
        session.flush()
        return {
            "message_id": assistant_message.id,
            "answer": answer,
            "response_count": len(responses),
            "actions": mutation.results,
            "workspace_actions": assistant_payload["workspace_actions"],
            "survey": _survey_json(session, row, include_responses=True),
        }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the surveys routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/surveys", status_code=201)
    def create_survey(
        body: SurveyCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            org = session.get(Org, ctx.org_id)
            assert org is not None
            if body.project_id is not None:
                project = session.get(Project, body.project_id)
                if project is None or project.org_id != ctx.org_id:
                    raise HTTPException(404, "project not found")
            questions = normalize_questions(body.questions) or [
                {
                    "id": "q1",
                    "title": "What would you like us to know?",
                    "description": "",
                    "type": "long_text",
                    "required": False,
                    "options": [],
                    "min": None,
                    "max": None,
                }
            ]
            try:
                check_survey_questions(org, len(questions))
            except EntitlementError as exc:
                raise _http_402(exc) from exc
            row = SurveyRow(
                org_id=ctx.org_id,
                project_id=body.project_id,
                title=body.title.strip(),
                description=body.description.strip(),
                questions=questions,
                settings={
                    "collect_identity": False,
                    "confirmation": "Thank you for taking part.",
                },
            )
            session.add(row)
            session.flush()
            return _survey_json(session, row)

    @router.get("/surveys")
    def list_surveys(
        limit: int = 200, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            rows = session.scalars(
                select(SurveyRow)
                .where(SurveyRow.org_id == ctx.org_id)
                .order_by(SurveyRow.updated_at.desc())
                .limit(max(1, min(limit, 500)))
            ).all()
            return [_survey_json(session, row) for row in rows]

    @router.get("/surveys/{survey_id}")
    def get_survey(survey_id: str, ctx: AuthContext = Depends(require_auth)) -> dict[str, Any]:
        with db_session() as session:
            return _survey_json(
                session, _owned_survey(session, survey_id, ctx), include_responses=True
            )

    @router.patch("/surveys/{survey_id}")
    def update_survey(
        survey_id: str, body: SurveyPatch, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_survey(session, survey_id, ctx)
            session.refresh(row, with_for_update=True)
            values = body.model_dump(exclude_unset=True)
            if "participant_information" in values and values["participant_information"] is None:
                values["participant_information"] = {}
            if "project_id" in values and values["project_id"] is not None:
                project = session.get(Project, values["project_id"])
                if project is None or project.org_id != ctx.org_id:
                    raise HTTPException(404, "project not found")
            if "questions" in values:
                questions = normalize_questions(values.pop("questions") or [])
                if not questions:
                    raise HTTPException(422, "a survey needs at least one question")
                org = session.get(Org, ctx.org_id)
                assert org is not None
                try:
                    check_survey_questions(org, len(questions))
                except EntitlementError as exc:
                    raise _http_402(exc) from exc
                row.questions = questions
            if "settings" in values:
                requested = values.pop("settings") or {}
                stored = dict(row.settings or {})
                row.settings = {
                    "collect_identity": bool(requested.get("collect_identity")),
                    "confirmation": str(
                        requested.get("confirmation") or "Thank you for taking part."
                    )[:500],
                    **(
                        {"password_hash": stored["password_hash"]}
                        if stored.get("password_hash")
                        else {}
                    ),
                    **(
                        {"result_dataset_id": stored["result_dataset_id"]}
                        if stored.get("result_dataset_id")
                        else {}
                    ),
                }
            for field, value in values.items():
                setattr(row, field, value.strip() if isinstance(value, str) else value)
            if body.status == "live":
                _require_survey_participant_information(row)
            row.updated_at = datetime.now(UTC)
            session.flush()
            return _survey_json(session, row, include_responses=True)

    @router.delete("/surveys/{survey_id}")
    def delete_survey(
        survey_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_survey(session, survey_id, ctx)
            session.execute(delete(SurveyMessageRow).where(SurveyMessageRow.survey_id == row.id))
            session.execute(delete(SurveyResponseRow).where(SurveyResponseRow.survey_id == row.id))
            session.execute(
                delete(WriterSurveyContextRow).where(WriterSurveyContextRow.survey_id == row.id)
            )
            session.delete(row)
        return {"ok": True}

    @router.put("/surveys/{survey_id}/password")
    def set_survey_password(
        survey_id: str,
        body: SurveyPasswordCreate,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_survey(session, survey_id, ctx)
            settings = dict(row.settings or {})
            settings["password_hash"] = hash_password(body.password)
            row.settings = settings
            row.updated_at = datetime.now(UTC)
            session.flush()
            return _survey_json(session, row, include_responses=True)

    @router.delete("/surveys/{survey_id}/password")
    def remove_survey_password(
        survey_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            row = _owned_survey(session, survey_id, ctx)
            settings = dict(row.settings or {})
            settings.pop("password_hash", None)
            row.settings = settings
            row.updated_at = datetime.now(UTC)
            session.flush()
            return _survey_json(session, row, include_responses=True)

    @router.get("/surveys/{survey_id}/chat")
    def survey_chat_history(
        survey_id: str, ctx: AuthContext = Depends(require_auth)
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            row = _owned_survey(session, survey_id, ctx)
            _persist_specialist_terminal_receipts_for_history(
                session,
                kind="survey",
                resource_id=survey_id,
                org_id=ctx.org_id,
                user_id=ctx.user_id,
            )
            messages = session.scalars(
                select(SurveyMessageRow)
                .where(SurveyMessageRow.survey_id == row.id)
                .order_by(SurveyMessageRow.created_at, SurveyMessageRow.id)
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

    @router.delete("/surveys/{survey_id}/chat")
    def clear_survey_chat(
        survey_id: str, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        with db_session() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            survey = _owned_survey(session, survey_id, ctx)
            return _reset_specialist_chat(
                session,
                kind="survey",
                resource_id=survey.public_id,
                resource=survey,
                org_id=ctx.org_id,
            )

    router.post("/surveys/{survey_id}/chat")(survey_chat)

    @router.post("/surveys/{survey_id}/chat/stream")
    def survey_chat_stream(
        survey_id: str,
        body: SurveyChatCreate,
        request: Request,
        ctx: AuthContext = Depends(require_auth),
    ) -> StreamingResponse:
        return _specialist_chat_sse(
            kind="survey",
            resource_id=survey_id,
            org_id=ctx.org_id,
            user_id=ctx.user_id,
            turn_id=body.turn_id,
            request_payload=body.model_dump(mode="json", exclude={"turn_id"}),
            last_event_id=_last_sse_event_id(request),
            worker=lambda: survey_chat(survey_id, body, ctx),
            authorize=lambda session: _owned_survey(session, survey_id, ctx),
        )

    @router.post("/surveys/{survey_id}/chat/{message_id}/apply")
    def apply_survey_proposal(
        survey_id: str, message_id: int, ctx: AuthContext = Depends(require_auth)
    ) -> dict[str, Any]:
        """Land a staged survey-agent proposal on the current survey state.

        The stored raw actions re-run through the same validation as a live
        turn, so response-protection rules hold at apply time, not at
        proposal time."""
        with db_session() as session:
            row = _owned_survey(session, survey_id, ctx)
            message = session.get(SurveyMessageRow, message_id)
            if (
                message is None
                or message.survey_id != row.id
                or message.org_id != ctx.org_id
                or (message.role != "assistant")
            ):
                raise HTTPException(404, "proposal not found")
            payload = dict(message.payload or {})
            proposed = payload.get("proposed_actions")
            if payload.get("proposal_status") != "pending" or not isinstance(proposed, list):
                raise HTTPException(409, "this proposal was already resolved")
            response_count = (
                session.scalar(
                    select(func.count(SurveyResponseRow.id)).where(
                        SurveyResponseRow.survey_id == row.id
                    )
                )
                or 0
            )
            mutation = apply_survey_actions(
                title=row.title,
                description=row.description,
                questions=list(row.questions or []),
                settings=dict(row.settings or {}),
                actions=proposed,
                response_count=response_count,
            )
            if mutation.changed:
                row.title = mutation.title
                row.description = mutation.description
                row.questions = mutation.questions
                row.settings = mutation.settings
                row.updated_at = datetime.now(UTC)
            payload["proposal_status"] = "applied"
            payload["actions"] = mutation.results
            payload["survey_updated"] = mutation.changed
            message.payload = payload
            session.flush()
            return {
                "survey": _survey_json(session, row, include_responses=True),
                "actions": mutation.results,
                "survey_updated": mutation.changed,
            }

    @router.get("/surveys/{survey_id}/export.csv")
    def export_survey_csv(survey_id: str, ctx: AuthContext = Depends(require_auth)) -> Response:
        with db_session() as session:
            row = _owned_survey(session, survey_id, ctx)
            responses = session.scalars(
                select(SurveyResponseRow)
                .where(SurveyResponseRow.survey_id == row.id)
                .order_by(SurveyResponseRow.id)
            ).all()
            filename = re.sub("[^a-zA-Z0-9_-]+", "-", row.title).strip("-") or "survey"
            return Response(
                _survey_csv_blob(row, list(responses)),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'},
            )

    @router.post("/surveys/{survey_id}/dataset", status_code=201)
    def import_survey_dataset(
        survey_id: str,
        body: SurveyDatasetImport,
        ctx: AuthContext = Depends(require_session),
    ) -> dict[str, Any]:
        """Create or refresh a versioned Data Hub snapshot and optionally link it to Writer."""
        resolved_dataset_id = 0
        resolved_version = 1
        filename = ""
        blob = b""
        with db_session() as session:
            row = _owned_survey(session, survey_id, ctx)
            responses = list(
                session.scalars(
                    select(SurveyResponseRow)
                    .where(SurveyResponseRow.survey_id == row.id)
                    .order_by(SurveyResponseRow.id)
                ).all()
            )
            if not responses:
                raise HTTPException(409, "collect at least one response before importing results")
            blob = _survey_csv_blob(row, responses)
            filename = f"survey-{row.public_id}-responses.csv"
            parsed = parse_dataset(blob, filename)
            settings = dict(row.settings or {})
            public_dataset_id = str(settings.get("result_dataset_id") or "")
            dataset = (
                session.scalar(
                    select(ResearchDatasetRow).where(
                        ResearchDatasetRow.public_id == public_dataset_id,
                        ResearchDatasetRow.org_id == ctx.org_id,
                    )
                )
                if public_dataset_id
                else None
            )
            provenance = f"Response-level export from SixSentences survey {row.public_id}. Snapshot generated {datetime.now(UTC).isoformat()}."
            description = f"{len(responses)} responses to {row.title}. Question labels are preserved as columns; the source survey remains the authoritative record."
            if dataset is None:
                _require_storage(session, ctx, len(blob) * 2)
                dataset = ResearchDatasetRow(
                    org_id=ctx.org_id,
                    project_id=row.project_id,
                    name=f"{row.title} — survey responses",
                    filename=filename,
                    description=description,
                    provenance=provenance,
                    license="Workspace research data",
                    format=parsed.format,
                    row_count=len(parsed.rows),
                    byte_size=len(blob),
                    profile=parsed.profile,
                )
                session.add(dataset)
                session.flush()
                settings["result_dataset_id"] = dataset.public_id
                row.settings = settings
                resolved_version = 1
            else:
                _require_storage(session, ctx, len(blob))
                latest = session.scalar(
                    select(func.max(DatasetVersionRow.version)).where(
                        DatasetVersionRow.dataset_id == dataset.id
                    )
                )
                resolved_version = int(latest or 0) + 1
                dataset.project_id = row.project_id
                dataset.name = f"{row.title} — survey responses"
                dataset.filename = filename
                dataset.description = description
                dataset.provenance = provenance
                dataset.format = parsed.format
                dataset.row_count = len(parsed.rows)
                dataset.byte_size = len(blob)
                dataset.profile = parsed.profile
                dataset.updated_at = datetime.now(UTC)
            session.add(
                DatasetVersionRow(
                    org_id=ctx.org_id,
                    dataset_id=dataset.id,
                    version=resolved_version,
                    filename=filename,
                    checksum=hashlib.sha256(blob).hexdigest(),
                    byte_size=len(blob),
                    row_count=len(parsed.rows),
                    profile=parsed.profile,
                    note=f"Survey sync with {len(responses)} responses",
                    created_by=ctx.user_id,
                )
            )
            writer_linked = False
            if body.writer_id:
                document = _owned_writer_doc(session, body.writer_id, ctx)
                linked = list(document.dataset_ids or [])
                if dataset.public_id not in linked:
                    document.dataset_ids = [*linked, dataset.public_id]
                writer_linked = True
            row.updated_at = datetime.now(UTC)
            session.flush()
            resolved_dataset_id = dataset.id
            payload = {
                "dataset": _dataset_json(dataset, full=True),
                "version": resolved_version,
                "writer_linked": writer_linked,
            }
        _dataset_path(resolved_dataset_id, filename).write_bytes(blob)
        _dataset_version_path(resolved_dataset_id, resolved_version, filename).write_bytes(blob)
        return payload

    return router

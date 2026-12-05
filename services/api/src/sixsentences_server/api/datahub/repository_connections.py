"""Data Hub service: repository connections routes (3 operations under /repository-connections)."""

import json
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.datahub.helpers import _owned_repository_connection
from sixsentences_server.api.shared.auth import require_session
from sixsentences_server.api.shared.documents import _capture_transaction_lock
from sixsentences_server.api.shared.entitlements import _require_capability
from sixsentences_server.api.shared.http import _rate_limit_allowed
from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.credentials import CredentialError, encrypt_credential
from sixsentences_server.core.db import RepositoryAnalysisRow, RepositoryConnectionRow, db_session
from sixsentences_server.core.entitlements import finish_ai_action
from sixsentences_server.core.plans import Capability
from sixsentences_server.core.ratelimit import build_rate_limiter
from sixsentences_server.jobs import cancel_repository_analysis_jobs
from sixsentences_server.repositories.ingest import (
    RepositoryIngestError,
    github_repository_record,
    parse_public_github_repository,
    probe_github_archive_access,
    resolve_github_ref,
)

_repository_connection_limiter = build_rate_limiter(
    "repository-connection-user", max_hits=6, window_seconds=300.0
)


_GITHUB_PAT_STORAGE_VERSION = "github-pat-storage-v1"


_MAX_REPOSITORY_CONNECTIONS_PER_USER = 20


class RepositoryConnectionCreate(BaseModel):
    """One write-only PAT bound to an exact private GitHub repository."""

    model_config = ConfigDict(extra="forbid")
    repository_url: str = Field(min_length=20, max_length=500)
    access_token: SecretStr
    credential_storage_confirmed: Literal[True]


def _repository_connection_json(row: RepositoryConnectionRow) -> dict[str, Any]:

    def timestamp(value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()

    return {
        "id": row.public_id,
        "provider": "github",
        "repository_url": row.repository_url,
        "owner": row.owner,
        "name": row.name,
        "created_at": timestamp(row.created_at),
        "updated_at": timestamp(row.updated_at),
        "last_used_at": timestamp(row.last_used_at),
    }


def build_router(ctx: AppContext) -> APIRouter:
    """Register the repository connections routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.get("/repository-connections")
    def list_repository_connections(
        ctx: AuthContext = Depends(require_session),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            rows = session.scalars(
                select(RepositoryConnectionRow)
                .where(
                    RepositoryConnectionRow.org_id == ctx.org_id,
                    RepositoryConnectionRow.creator_user_id == ctx.user_id,
                )
                .options(
                    load_only(
                        RepositoryConnectionRow.public_id,
                        RepositoryConnectionRow.repository_url,
                        RepositoryConnectionRow.owner,
                        RepositoryConnectionRow.name,
                        RepositoryConnectionRow.created_at,
                        RepositoryConnectionRow.updated_at,
                        RepositoryConnectionRow.last_used_at,
                    )
                )
                .order_by(RepositoryConnectionRow.created_at, RepositoryConnectionRow.id)
            ).all()
            return [_repository_connection_json(row) for row in rows]

    @router.post("/repository-connections", status_code=201)
    def create_repository_connection(
        body: RepositoryConnectionCreate, ctx: AuthContext = Depends(require_session)
    ) -> dict[str, Any]:
        """Persist an explicitly consented, repository-bound PAT ciphertext."""
        if not get_settings().repository_analysis_enabled:
            raise HTTPException(
                409,
                {
                    "code": "repository_analysis_disabled",
                    "message": "Repository analysis is temporarily disabled by the operator.",
                },
            )
        try:
            requested_repository = parse_public_github_repository(body.repository_url)
        except RepositoryIngestError as exc:
            raise HTTPException(422, {"code": exc.code, "message": str(exc)}) from exc
        if not _rate_limit_allowed(_repository_connection_limiter, str(ctx.user_id)):
            raise HTTPException(
                429,
                {
                    "code": "repository_connection_rate_limited",
                    "message": "Too many GitHub connection attempts. Try again later.",
                },
                headers={"Retry-After": "300"},
            )
        with db_session() as session:
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
            if (
                int(
                    session.scalar(
                        select(func.count())
                        .select_from(RepositoryConnectionRow)
                        .where(
                            RepositoryConnectionRow.org_id == ctx.org_id,
                            RepositoryConnectionRow.creator_user_id == ctx.user_id,
                        )
                    )
                    or 0
                )
                >= _MAX_REPOSITORY_CONNECTIONS_PER_USER
            ):
                raise HTTPException(
                    409,
                    {
                        "code": "repository_connection_limit_reached",
                        "message": "Disconnect a repository before connecting another one.",
                    },
                )
        access_token = body.access_token.get_secret_value()
        if (
            not access_token
            or len(access_token) > 1024
            or access_token != access_token.strip()
            or any(not 33 <= ord(character) <= 126 for character in access_token)
        ):
            raise HTTPException(
                422,
                {
                    "code": "github_connection_failed",
                    "message": "GitHub could not authorize this credential.",
                },
            )
        try:
            encrypt_credential("repository-connection-configuration-probe")
        except CredentialError as exc:
            raise HTTPException(
                503,
                {
                    "code": "repository_credentials_unavailable",
                    "message": "Encrypted repository connections are unavailable.",
                },
            ) from exc
        try:
            record = github_repository_record(requested_repository, access_token=access_token)
            canonical_repository = parse_public_github_repository(str(record["repository_url"]))
            actual_ref, commit_sha = resolve_github_ref(
                canonical_repository,
                str(record.get("default_branch") or "") or None,
                access_token=access_token,
            )
            del actual_ref
            probe_github_archive_access(canonical_repository, commit_sha, access_token=access_token)
            encrypted = encrypt_credential(
                json.dumps(
                    {
                        "version": 1,
                        "org_id": ctx.org_id,
                        "creator_user_id": ctx.user_id,
                        "github_repository_id": int(record["id"]),
                        "access_token": access_token,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
        except CredentialError as exc:
            raise HTTPException(
                503,
                {
                    "code": "repository_credentials_unavailable",
                    "message": "Encrypted repository connections are unavailable.",
                },
            ) from exc
        except RepositoryIngestError as exc:
            raise HTTPException(
                422,
                {
                    "code": "github_connection_failed",
                    "message": "GitHub could not authorize read-only access to this private repository.",
                },
            ) from exc
        finally:
            access_token = ""
        now = datetime.now(UTC)
        with db_session() as session:
            _capture_transaction_lock(
                session, ctx.org_id, f"repository-connection-user:{ctx.user_id}"
            )
            _require_capability(session, ctx, Capability.STUDIO_BASIC)
            existing = session.scalar(
                select(RepositoryConnectionRow).where(
                    RepositoryConnectionRow.org_id == ctx.org_id,
                    RepositoryConnectionRow.creator_user_id == ctx.user_id,
                    RepositoryConnectionRow.github_repository_id == int(record["id"]),
                )
            )
            if existing is not None:
                raise HTTPException(
                    409,
                    {
                        "code": "repository_connection_exists",
                        "message": "This private repository is already connected.",
                    },
                )
            count = int(
                session.scalar(
                    select(func.count())
                    .select_from(RepositoryConnectionRow)
                    .where(
                        RepositoryConnectionRow.org_id == ctx.org_id,
                        RepositoryConnectionRow.creator_user_id == ctx.user_id,
                    )
                )
                or 0
            )
            if count >= _MAX_REPOSITORY_CONNECTIONS_PER_USER:
                raise HTTPException(
                    409,
                    {
                        "code": "repository_connection_limit_reached",
                        "message": "Disconnect a repository before connecting another one.",
                    },
                )
            connection = RepositoryConnectionRow(
                org_id=ctx.org_id,
                creator_user_id=ctx.user_id,
                provider="github",
                github_repository_id=int(record["id"]),
                full_name=str(record["full_name"]),
                repository_url=str(record["repository_url"]),
                owner=str(record["owner"]),
                name=str(record["name"]),
                repository_visibility=str(record["visibility"]),
                credential_encrypted=encrypted,
                credential_storage_version=_GITHUB_PAT_STORAGE_VERSION,
                credential_storage_confirmed_at=now,
                created_at=now,
                updated_at=now,
            )
            try:
                with session.begin_nested():
                    session.add(connection)
                    session.flush()
            except IntegrityError as exc:
                raise HTTPException(
                    409,
                    {
                        "code": "repository_connection_exists",
                        "message": "This private repository is already connected.",
                    },
                ) from exc
            return _repository_connection_json(connection)

    @router.delete("/repository-connections/{connection_id}", status_code=204)
    def delete_repository_connection(
        connection_id: str, ctx: AuthContext = Depends(require_session)
    ) -> Response:
        with db_session() as session:
            _capture_transaction_lock(
                session, ctx.org_id, f"repository-connection-user:{ctx.user_id}"
            )
            connection = _owned_repository_connection(session, connection_id, ctx, lock=True)
            analyses = list(
                session.scalars(
                    select(RepositoryAnalysisRow)
                    .where(
                        RepositoryAnalysisRow.org_id == ctx.org_id,
                        RepositoryAnalysisRow.creator_user_id == ctx.user_id,
                        RepositoryAnalysisRow.repository_connection_id == connection.id,
                    )
                    .order_by(RepositoryAnalysisRow.id)
                    .with_for_update()
                ).all()
            )
            active = [row for row in analyses if row.status in {"queued", "fetching", "analyzing"}]
            cancel_repository_analysis_jobs(session, [row.id for row in active])
            now = datetime.now(UTC)
            for row in active:
                row.cancel_requested = True
                row.status = "cancelled"
                row.error = "Repository connection was disconnected."
                row.error_code = "repository_connection_revoked"
                row.finished_at = now
                row.updated_at = now
                finish_ai_action(session, row.action_id, status="cancelled")
            for row in analyses:
                row.repository_connection_id = None
            connection.credential_encrypted = ""
            session.delete(connection)
        return Response(status_code=204)

    return router

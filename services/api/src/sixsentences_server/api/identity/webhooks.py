"""Identity service: webhooks routes (3 operations under /webhooks)."""

import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from sixsentences_server.api.context import AppContext
from sixsentences_server.api.shared.auth import require_owner
from sixsentences_server.api.shared.entitlements import _require_capability
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import Webhook, db_session
from sixsentences_server.core.notifications import is_safe_url
from sixsentences_server.core.plans import Capability


class WebhookCreate(BaseModel):
    url: str = Field(max_length=2000)
    events: list[str] = Field(default=[], max_length=20)
    secret: str = Field(default="", max_length=200)


def build_router(ctx: AppContext) -> APIRouter:
    """Register the webhooks routes."""
    router = APIRouter(dependency_overrides_provider=ctx.app)

    @router.post("/webhooks", status_code=201)
    def create_webhook(
        body: WebhookCreate, ctx: AuthContext = Depends(require_owner)
    ) -> dict[str, Any]:
        if not is_safe_url(body.url):
            raise HTTPException(422, "webhook url must be http(s) to a public host")
        secret = body.secret or secrets.token_hex(16)
        with db_session() as session:
            _require_capability(session, ctx, Capability.AUTOMATION)
            hook = Webhook(org_id=ctx.org_id, url=body.url, secret=secret, events=body.events)
            session.add(hook)
            session.flush()
            return {
                "id": hook.id,
                "url": hook.url,
                "events": hook.events,
                "secret": secret,
                "note": "store the secret; deliveries are signed with it (HMAC-SHA256)",
            }

    @router.get("/webhooks")
    def list_webhooks(
        ctx: AuthContext = Depends(require_owner),
    ) -> list[dict[str, Any]]:
        with db_session() as session:
            hooks = session.scalars(
                select(Webhook).where(Webhook.org_id == ctx.org_id).order_by(Webhook.id)
            ).all()
            return [
                {"id": h.id, "url": h.url, "events": h.events, "active": h.active} for h in hooks
            ]

    @router.delete("/webhooks/{hook_id}")
    def delete_webhook(hook_id: int, ctx: AuthContext = Depends(require_owner)) -> dict[str, Any]:
        with db_session() as session:
            hook = session.get(Webhook, hook_id)
            if hook is None or hook.org_id != ctx.org_id:
                raise HTTPException(404, "webhook not found")
            session.delete(hook)
            return {"deleted": hook_id}

    return router

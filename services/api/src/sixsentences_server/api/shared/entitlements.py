"""Entitlements helpers used by several services; they become service APIs once databases separate."""

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from sixsentences_server.config import get_settings
from sixsentences_server.core.auth import AuthContext
from sixsentences_server.core.db import CapacityReservationRow, Org
from sixsentences_server.core.entitlements import (
    EntitlementError,
    check_capability,
    check_storage_available,
    finish_ai_action,
)
from sixsentences_server.core.plans import Capability, Plan
from sixsentences_server.ops.status import StorageCapacityError


def _finish_resource_actions(
    session: Session,
    resource_type: str,
    resource_id: str | int,
    *,
    status: str = "deleted",
) -> None:
    rows = session.scalars(
        select(CapacityReservationRow).where(
            CapacityReservationRow.resource_type == resource_type,
            CapacityReservationRow.resource_id == str(resource_id),
            CapacityReservationRow.status == "active",
        )
    ).all()
    for row in rows:
        finish_ai_action(session, row.action_id, status=status)


def _http_402(exc: EntitlementError) -> HTTPException:
    status = 429 if "capacity" in exc.code or "limit" in exc.code else 403
    return HTTPException(status, {"error": str(exc), "code": exc.code})


def _require_web_search_runtime(requested: bool) -> None:
    """Reject unavailable web-search work before any capacity is reserved.

    The public capability contract exposes only this boolean result; API keys
    and the separate processor-terms confirmation remain server-side.
    """
    if requested and (not get_settings().websearch_enabled):
        raise HTTPException(
            409,
            {
                "code": "web_search_unavailable",
                "message": "Web source search is not available on this deployment.",
            },
        )


def _require_pubmed_runtime(requested: bool) -> None:
    """Reject PubMed retrieval unless the deployment explicitly enables it."""

    if requested and not get_settings().pubmed_ready:
        raise HTTPException(
            409,
            {
                "code": "pubmed_unavailable",
                "message": "PubMed discovery is not available on this deployment.",
            },
        )


def _require_public_web_search_scope(requested: bool, confirmed: bool) -> None:
    """Require an explicit per-run acknowledgement before web-search egress."""
    if requested and (not confirmed):
        raise HTTPException(
            422,
            {
                "code": "web_search_public_scope_confirmation_required",
                "message": "Confirm that the web search uses only public, non-confidential search terms and contains no personal or sensitive data.",
            },
        )


def _require_capability(session: Session, ctx: AuthContext, capability: Capability) -> Plan:
    """Enforce a product bundle without duplicating 402 response plumbing."""
    org = session.get(Org, ctx.org_id)
    assert org is not None
    try:
        return check_capability(org, capability)
    except EntitlementError as exc:
        raise _http_402(exc) from exc


def _require_storage(
    session: Session,
    ctx: AuthContext,
    incoming_bytes: int,
    *,
    document_checksum: str | None = None,
) -> Plan:
    """Enforce workspace storage before a persistent file is written."""
    org = session.get(Org, ctx.org_id)
    assert org is not None
    try:
        return check_storage_available(
            session, org, incoming_bytes, document_checksum=document_checksum
        )
    except StorageCapacityError as exc:
        raise HTTPException(503, str(exc)) from exc
    except EntitlementError as exc:
        raise _http_402(exc) from exc

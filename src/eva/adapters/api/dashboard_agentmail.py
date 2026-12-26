"""Owner cockpit approval is separate from the model's draft tool."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from eva.adapters.api.dashboard_initiatives import require_private_view
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
from eva.adapters.postgres.people_memory_overview import require_private_owner_binding
from eva.providers.agentmail import load_owner_agentmail_review


def _current_owner_review(runtime):
    engine = runtime._engine
    owner = runtime._dashboard_owner_principal_id
    binding = runtime._dashboard_principal_binding_id
    scope = runtime._dashboard_authority_scope
    if owner is None or binding is None or scope is None:
        raise ValueError("Current owner binding required")
    with engine.begin() as conn:
        PostgresOperationalTimeline(engine, scope).apply_scope(conn)
        authority = require_private_owner_binding(
            conn, scope=scope, owner=owner, binding=binding,
            now=datetime.now(timezone.utc).replace(microsecond=0),
        )
        if (authority.provider_id, authority.channel_id) not in {
            ("telegram", "private"), ("eva-dashboard", "owner-local"),
        }:
            raise ValueError("Current owner binding required")
    return load_owner_agentmail_review(
        engine, tenant_id=runtime._runtime_tenant_id,
        installation_id=runtime._runtime_installation_id, owner=owner,
    )


def install_dashboard_agentmail(app, *, access, runtime) -> None:
    @app.post("/internal/v1/dashboard/work/mail_review")
    def review(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require_local_work(request)
        if (request.query_params or request.headers.get("origin") != str(request.base_url).rstrip("/")
                or request.headers.get("sec-fetch-site") != "same-origin"):
            raise HTTPException(403, "owner cockpit origin required")
        if sum(len(str(key)) + len(str(value)) for key, value in payload.items()) > 1_000:
            raise HTTPException(422, "invalid mail review request")
        # This route is installed before the generic /work/{operation} endpoint.
        action = payload.get("operation")
        try:
            if action == "latest" and set(payload) == {"operation"}:
                draft_id = None
                review_id = None
            elif action in ("status", "privacy") and set(payload) == {"operation", "draft_id"}:
                draft_id = UUID(payload["draft_id"])
                review_id = None
            elif action == "select" and set(payload) == {"operation", "draft_id", "recipient"}:
                draft_id = UUID(payload["draft_id"])
                if not isinstance(payload["recipient"], str):
                    raise ValueError()
                review_id = None
            elif action in ("approve", "cancel") and set(payload) == {"operation", "draft_id", "review_id"}:
                draft_id = UUID(payload["draft_id"])
                review_id = None if action == "cancel" and payload["review_id"] is None else UUID(payload["review_id"])
            else:
                raise ValueError()
        except (ValueError, AttributeError, TypeError):
            raise HTTPException(422, "invalid mail review request") from None
        shielded = False
        try:
            require_private_view()
        except HTTPException:
            if action != "cancel":
                raise
            shielded = True
        try:
            binding = runtime._dashboard_principal_binding_id
            service = _current_owner_review(runtime)
            if service is None:
                result = {"state": "unavailable"}
            elif draft_id is None:
                result = service.latest()
            elif action == "privacy":
                row = service.ledger.current(draft_id)
                visible = row and row["binding_sha256"] == service.binding and row["state"] == "draft"
                result = {"state": "private" if visible else "unavailable"}
            elif action == "status":
                result = service.status(draft_id)
            elif action == "select":
                result = service.select_recipient(draft_id, payload["recipient"])
            elif action == "approve" and review_id is not None:
                def still_authorized():
                    # An original-message read can take time. Recheck the exact
                    # active owner and loaded sender just before the atomic claim.
                    current = _current_owner_review(runtime)
                    require_private_view()
                    return (current is not None and runtime._dashboard_principal_binding_id == binding
                            and current.ledger.owner == service.ledger.owner
                            and current.binding == service.binding)

                result = service.approve(draft_id, review_id, still_authorized=still_authorized)
            else:
                result = service.cancel(draft_id, review_id)
        except HTTPException:
            raise
        except ValueError:
            raise HTTPException(422, "check the owner e-mail address or current mail configuration") from None
        except Exception:
            raise HTTPException(503, "mail review unavailable; do not resend an uncertain result") from None
        try:
            require_private_view()
        except HTTPException:
            if action != "cancel":
                raise
            shielded = True
        return JSONResponse({"state": "unavailable"} if shielded else result, headers={"Cache-Control": "no-store"})

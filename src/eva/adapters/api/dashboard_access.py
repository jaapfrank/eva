"""Small, secret-free-at-rest access boundary for Eva's local cockpit."""

from __future__ import annotations

import base64
import hmac
import re
from dataclasses import dataclass
import secrets

from fastapi import HTTPException, Request


_BASIC_OWNER = "eva-owner"
_MINIMUM_TOKEN_LENGTH = 32
_MAXIMUM_TOKEN_LENGTH = 1024


from eva.contracts.dashboard_access_token import validate_dashboard_access_token


@dataclass(frozen=True, slots=True)
class DashboardAccess:
    """Optional owner gate; absent only for the local read-only development view."""

    token: str | None = None

    def __post_init__(self) -> None:
        if self.token is not None:
            validate_dashboard_access_token(self.token)

    def require(self, request: Request) -> None:
        if self.token is None:
            return
        candidate = _candidate_from_authorization(request.headers.get("authorization"))
        if candidate is not None and secrets.compare_digest(candidate, self.token):
            return
        raise HTTPException(
            status_code=401,
            detail="dashboard authentication required",
            headers={
                "Cache-Control": "no-store",
                "WWW-Authenticate": 'Basic realm="Eva cockpit", charset="UTF-8"',
            },
        )


    def require_local_work(self, request: Request) -> None:
        """Authorize a method and path selected by the real host owner proxy."""
        message = f"eva-local-work-route-v1\n{request.method}\n{request.url.path}"
        self._require_local_work_proof(request, message)

    def require_local_work_return(self, request: Request, *, operation: str) -> None:
        """Keep the original return proof compatible across a rolling update."""
        self._require_local_work_proof(request, f"eva-local-work-return-v1\n{operation}")

    def _require_local_work_proof(self, request: Request, message: str) -> None:
        self.require(request)
        proof = request.headers.get("x-eva-local-work-proof", "")
        host = request.client.host if request.client else None
        if (
            self.token is not None
            and host in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
            and re.fullmatch(r"[0-9a-f]{64}", proof)
        ):
            expected = hmac.new(self.token.encode("utf-8"), message.encode("utf-8"), "sha256").hexdigest()
            if hmac.compare_digest(proof, expected):
                return
        raise HTTPException(403, "host owner work access required", headers={"Cache-Control": "no-store"})


def _candidate_from_authorization(raw: str | None) -> str | None:
    if not raw:
        return None
    scheme, separator, value = raw.partition(" ")
    if not separator or not value or value.strip() != value:
        return None
    if scheme.casefold() == "bearer":
        return value
    if scheme.casefold() != "basic":
        return None
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except (UnicodeDecodeError, ValueError):
        return None
    username, separator, password = decoded.partition(":")
    if not separator or username != _BASIC_OWNER:
        return None
    return password


__all__ = ["DashboardAccess", "validate_dashboard_access_token"]

"""Exact official Home Assistant Assist-MCP effect transport."""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
import json
import threading
import time
from typing import Any
from urllib import error, request

from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256


class HomeAssistantMcpError(RuntimeError):
    """The admitted Assist effect failed closed."""


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HomeAssistantMcpError("Home Assistant MCP lifecycle timed out")
    return remaining


@contextmanager
def _locked(lock, deadline):
    if not lock.acquire(timeout=_remaining(deadline)):
        raise HomeAssistantMcpError("Home Assistant catalog lock timed out")
    try:
        _remaining(deadline)
        yield
    finally:
        lock.release()


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        del req, fp, code, msg, headers, newurl
        return None


@dataclass(frozen=True)
class _Catalog:
    payload: bytes
    expires_at: float
    headers: dict[str, str]


class HomeAssistantAssistClient:
    """Provider-owned, bounded Assist discovery cache; effects are never retried.

    Endpoint, credentials, granted scope and the observed HA version are immutable
    bindings. Their owner must replace the client when any binding changes. HA's
    Assist endpoint has no catalog-change notifications, so expiry and explicit
    refresh are the discovery boundaries, rather than instantaneous invalidation.
    """

    def __init__(self, *, base_url: str, token: str, scope_binding: str = "",
                 server_version: str = "", catalog_ttl_seconds: float = 60) -> None:
        if not 0 < catalog_ttl_seconds <= 300:
            raise ValueError("Home Assistant MCP catalog lifetime must be within 300 seconds")
        self._endpoint = f"{base_url.rstrip('/')}/api/mcp/assist"
        self._token = token
        self._ttl = catalog_ttl_seconds
        self._binding = canonical_sha256({
            "endpoint": self.endpoint, "credential_sha256": canonical_sha256(token),
            "scope": scope_binding, "server_version": server_version,
        })
        self._opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
        self._catalog: _Catalog | None = None
        self._lock = threading.Lock()
        self._request_id = 0

    @property
    def endpoint(self) -> str:
        return self._endpoint

    def matches(self, *, base_url: str, token: str) -> bool:
        return self.endpoint == f"{base_url.rstrip('/')}/api/mcp/assist" and self._token == token

    def invalidate(self) -> None:
        with self._lock:
            self._catalog = None

    def _next_id(self) -> int:
        # Discovery already owns this lock; use only from its caller or under it.
        self._request_id += 1
        return self._request_id

    def _post(self, payload: dict[str, JsonValue], *, headers: dict[str, str],
              deadline: float, status: int = 200) -> tuple[dict[str, Any], str | None]:
        if payload.get("method") == "tools/call":
            from eva.adapters.postgres.connector_results import check_capture_authority
            check_capture_authority()
        remaining = _remaining(deadline)
        try:
            response = self._opener.open(
                request.Request(self.endpoint, data=canonical_json_bytes(payload), headers=headers, method="POST"),
                timeout=remaining,
            )
            with response:
                raw = response.read(1_048_577)
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
                observed_status = response.status
                session_id = response.headers.get("Mcp-Session-Id")
        except (error.HTTPError, error.URLError, OSError) as exc:
            raise HomeAssistantMcpError("Home Assistant MCP endpoint failed") from exc
        return engine().ha_mcp_result(payload, raw, content_type, observed_status, status), session_id

    def _catalog_locked(self, *, deadline: float, force_refresh: bool) -> _Catalog:
        if not force_refresh and self._catalog is not None and time.monotonic() < self._catalog.expires_at:
            return self._catalog
        self._catalog = None
        selected = engine().ha_mcp_discover(self, deadline)
        self._catalog = selected
        return selected

    def catalog(self, timeout: float, *, force_refresh: bool = False) -> dict[str, Any]:
        """Discover without invoking tools; returned data cannot mutate the cache."""
        deadline = time.monotonic() + timeout
        with _locked(self._lock, deadline):
            try:
                selected = self._catalog_locked(deadline=deadline, force_refresh=force_refresh)
                return json.loads(selected.payload)
            except HomeAssistantMcpError:
                self._catalog = None
                raise

    def effect(self, *, timeout: float, tool_name: str, entity_id: str,
               expected_catalog_sha256: str | None = None) -> tuple[dict[str, Any], str]:
        deadline = time.monotonic() + timeout
        with _locked(self._lock, deadline):
            try:
                selected = self._catalog_locked(deadline=deadline, force_refresh=False)
                catalog = json.loads(selected.payload)
                chosen_name = engine().ha_mcp_select(catalog, tool_name, expected_catalog_sha256)
                request_id = self._next_id()
                headers = dict(selected.headers)
            except HomeAssistantMcpError:
                self._catalog = None
                raise
        try:
            called, _ = self._post({
                "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {"name": chosen_name, "arguments": {"name": entity_id}},
            }, headers=headers, deadline=deadline)
        except HomeAssistantMcpError:
            self.invalidate()
            raise
        return called, chosen_name


def call_assist_effect(
    *, base_url: str, token: str, timeout: int, domain: str, service: str, entity_id: str,
    client: HomeAssistantAssistClient | None = None, expected_catalog_sha256: str | None = None,
) -> dict[str, JsonValue]:
    """Attest and call one built-in on/off intent; return no provider payload."""
    if domain not in {"light", "switch"} or service not in {"turn_on", "turn_off"}:
        raise HomeAssistantMcpError("Home Assistant MCP effect is not admitted")
    selected = client or HomeAssistantAssistClient(base_url=base_url, token=token)
    if not selected.matches(base_url=base_url, token=token):
        raise HomeAssistantMcpError("Home Assistant MCP client binding differs")
    called, tool_name = selected.effect(
        timeout=timeout, tool_name="HassTurnOn" if service == "turn_on" else "HassTurnOff",
        entity_id=entity_id, expected_catalog_sha256=expected_catalog_sha256,
    )
    try:
        return engine().ha_mcp_receipt(called, entity_id, tool_name)
    except HomeAssistantMcpError:
        selected.invalidate()
        raise

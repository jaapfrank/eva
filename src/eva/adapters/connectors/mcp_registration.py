"""ContextForge registration and discovery; authority belongs to the caller.

This adapter neither infers permissions from discovery hints nor executes tools.
Registration names are deterministic so an interrupted request can read back its
own registration before attempting another creation.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any
from urllib import error, parse, request

from eva.application.task_runtime import engine
from eva.application.cancellation import check_cancellation


class McpRegistrationError(RuntimeError):
    pass


class McpRegistrationAbsent(McpRegistrationError):
    """A complete authorized catalog read found no matching registration."""


@dataclass(frozen=True, slots=True)
class McpRegistrationConfig:
    base_url: str
    registration_token: str = field(repr=False)
    allow_plain_http: bool = False
    timeout_seconds: int = 30
    maximum_response_bytes: int = 2 * 1024 * 1024
    visibility: str = "private"
    exclusive_owner_gateway: bool = False

    def __post_init__(self) -> None:
        engine().mcp_registration(self)


def canonical_mcp_endpoint(raw: str) -> str:
    """Normalize syntax only; a syntactically valid URL is not authorization."""
    return engine().mcp_endpoint(raw)


def registration_name(owner_key: str, endpoint: str) -> str:
    if not isinstance(owner_key, str) or not owner_key.strip():
        raise ValueError("MCP registration owner is required")
    binding = owner_key + "\0" + canonical_mcp_endpoint(endpoint)
    return "eva_connector_" + hashlib.sha256(binding.encode()).hexdigest()[:32]


class _NoRedirects(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise McpRegistrationError("MCP control plane redirect refused")


class ContextForgeRegistrationClient:
    def __init__(self, config: McpRegistrationConfig) -> None:
        self.config = config
        self._opener = request.build_opener(_NoRedirects())

    def _request(self, method: str, path: str, payload: dict | None = None) -> Any:
        check_cancellation()
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        req = request.Request(self.config.base_url.rstrip("/") + path, data=body,
            method=method, headers={"Authorization": "Bearer " + self.config.registration_token,
                                   "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self._opener.open(req, timeout=self.config.timeout_seconds) as response:
                raw = response.read(self.config.maximum_response_bytes + 1)
        except error.HTTPError as exc:
            # Error bodies can contain upstream credentials or reflected inputs.
            raise McpRegistrationError(f"MCP control plane returned HTTP {exc.code}") from None
        except (error.URLError, TimeoutError, OSError) as exc:
            raise McpRegistrationError("MCP control plane is unavailable") from exc
        check_cancellation()
        if len(raw) > self.config.maximum_response_bytes:
            raise McpRegistrationError("MCP discovery response exceeds its bound")
        try:
            return json.loads(raw)
        except (UnicodeError, ValueError) as exc:
            raise McpRegistrationError("MCP control plane response is invalid") from exc

    @staticmethod
    def _rows(value: Any) -> list[dict]:
        return engine().mcp_registration_rows(value, None, McpRegistrationError)

    @staticmethod
    def _validate_gateway(row: dict, *, name: str, endpoint: str) -> dict:
        if (row.get("name") != name or not isinstance(row.get("id"), str)
                or not row["id"] or canonical_mcp_endpoint(row.get("url", "")) != endpoint
                or row.get("transport") != "STREAMABLEHTTP"):
            raise McpRegistrationError("MCP registration identity differs")
        return row

    def find(self, *, owner_key: str, endpoint: str) -> dict | None:
        endpoint = canonical_mcp_endpoint(endpoint)
        name = registration_name(owner_key, endpoint)
        rows = self._rows(self._request("GET", "/gateways?include_pagination=false&limit=0"))
        matches = [row for row in rows if row.get("name") == name]
        if len(matches) > 1:
            raise McpRegistrationError("MCP registration name is ambiguous")
        return None if not matches else self._validate_gateway(matches[0], name=name, endpoint=endpoint)

    def register(self, *, owner_key: str, endpoint: str, upstream_auth: dict | None = None) -> dict:
        """Register after caller authorization; reuse only an exact own binding."""
        endpoint = canonical_mcp_endpoint(endpoint)
        existing = self.find(owner_key=owner_key, endpoint=endpoint)
        if existing is not None:
            return existing
        name = registration_name(owner_key, endpoint)
        payload = engine().mcp_registration_request(
            name, endpoint, self.config.visibility, upstream_auth, McpRegistrationError
        )
        try:
            value = self._request("POST", "/gateways", payload)
        except McpRegistrationError:
            # The POST may have reached the server before its response was lost.
            # Observe once; never blindly repeat a registration POST.
            observed = self.find(owner_key=owner_key, endpoint=endpoint)
            if observed is not None:
                return observed
            raise
        if not isinstance(value, dict):
            raise McpRegistrationError("MCP registration response is invalid")
        return self._validate_gateway(value, name=name, endpoint=endpoint)

    def discover(self, *, owner_key: str, endpoint: str) -> tuple[dict, list[dict]]:
        gateway = self.find(owner_key=owner_key, endpoint=endpoint)
        if gateway is None:
            raise McpRegistrationAbsent("MCP service is not registered")
        gateway_id = gateway["id"]
        query = parse.urlencode({"gateway_id": gateway_id, "include_pagination": "false", "limit": 0})
        data = self._request("GET", "/tools?" + query)
        return gateway, engine().mcp_registration_rows(data, gateway_id, McpRegistrationError)

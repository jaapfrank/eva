"""Read-only AgentMail inbox probe for the local installer verifier."""

from __future__ import annotations

import http.client
import ipaddress
from urllib.parse import quote, urlsplit

from eva.adapters.connectors.installer_probe_http import read_probe_json
from eva.application.installer import (
    InstallerProviderProbeError,
    InstallerProviderProbeObservation,
)
from eva.application.task_runtime import engine


class AgentMailInstallerReadOnlyProbe:
    """Verify one fixed inbox without reading messages or changing mail state."""

    def __init__(
        self,
        *,
        inbox_id: str,
        api_base_url: str = "https://api.agentmail.to/v0",
        allow_insecure_loopback_test: bool = False,
    ) -> None:
        parsed = urlsplit(api_base_url)
        engine().agentmail_probe_origin(inbox_id, parsed, allow_insecure_loopback_test, ipaddress.ip_address)
        if parsed.hostname is None:
            raise ValueError("AgentMail verification origin is invalid")
        self._inbox_id = inbox_id
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port

    def _connect(self, timeout_seconds: float) -> http.client.HTTPConnection:
        connection_type = (
            http.client.HTTPSConnection
            if self._scheme == "https"
            else http.client.HTTPConnection
        )
        return connection_type(
            self._host,
            port=self._port,
            timeout=timeout_seconds,
        )

    def read_only_probe(
        self, *, secret: memoryview, timeout_seconds: float
    ) -> InstallerProviderProbeObservation:
        payload = read_probe_json(
            self._connect,
            secret=secret,
            timeout_seconds=timeout_seconds,
            path="/v0/inboxes/" + quote(self._inbox_id, safe="@._+-"),
            unauthorized_statuses=(401, 403, 404),
        )
        if not engine().agentmail_probe_reply(payload, self._inbox_id):
            raise InstallerProviderProbeError("invalid_response")
        return InstallerProviderProbeObservation(
            check_id="email.identity.read",
            outcome="ready",
            reason_code="verified",
        )


__all__ = ["AgentMailInstallerReadOnlyProbe"]

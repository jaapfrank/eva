"""Read-only AgentMail inbox probe for the local installer verifier."""

from __future__ import annotations

from eva.application.task_runtime import engine

import http.client
import ipaddress
import json
from urllib.parse import quote, urlsplit

from eva.application.installer import (
    InstallerProviderProbeError,
    InstallerProviderProbeObservation,
)


_MAX_RESPONSE_BYTES = 16_384
_MIN_KEY_BYTES = 16
_MAX_KEY_BYTES = 8_192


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

    def read_only_probe(
        self, *, secret: memoryview, timeout_seconds: float
    ) -> InstallerProviderProbeObservation:
        raw_key = bytes(secret)
        if not _MIN_KEY_BYTES <= len(raw_key) <= _MAX_KEY_BYTES or any(
            value <= 0x20 or value == 0x7F for value in raw_key
        ):
            raise InstallerProviderProbeError("unauthorized")
        try:
            api_key = raw_key.decode("ascii", errors="strict")
        except UnicodeDecodeError:
            raise InstallerProviderProbeError("unauthorized") from None
        connection_type = (
            http.client.HTTPSConnection
            if self._scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_type(
            self._host,
            port=self._port,
            timeout=timeout_seconds,
        )
        try:
            connection.request(
                "GET",
                "/v0/inboxes/" + quote(self._inbox_id, safe="@._+-"),
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {api_key}",
                    "User-Agent": "Eva2-Installer-Verification/1",
                },
            )
            response = connection.getresponse()
            status = response.status
            content_type = response.getheader("Content-Type", "")
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except TimeoutError:
            raise InstallerProviderProbeError("timeout") from None
        except (OSError, http.client.HTTPException):
            raise InstallerProviderProbeError("unreachable") from None
        finally:
            connection.close()
        if status in {401, 403, 404}:
            raise InstallerProviderProbeError("unauthorized")
        if status != 200:
            raise InstallerProviderProbeError("unreachable")
        if len(raw) > _MAX_RESPONSE_BYTES or not content_type.casefold().startswith(
            "application/json"
        ):
            raise InstallerProviderProbeError("invalid_response")
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise InstallerProviderProbeError("invalid_response") from None
        if not engine().agentmail_probe_reply(payload, self._inbox_id):
            raise InstallerProviderProbeError("invalid_response")
        return InstallerProviderProbeObservation(
            check_id="email.identity.read",
            outcome="ready",
            reason_code="verified",
        )


__all__ = ["AgentMailInstallerReadOnlyProbe"]

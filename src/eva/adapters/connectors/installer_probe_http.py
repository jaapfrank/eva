"""Bounded, read-only JSON requests for installer bearer-token probes."""

import http.client
import json
from collections.abc import Callable
from contextlib import closing

from eva.application.installer import InstallerProviderProbeError


_MAX_RESPONSE_BYTES = 16_384


def read_probe_json(
    connect: Callable[[float], http.client.HTTPConnection],
    *,
    secret: memoryview,
    timeout_seconds: float,
    path: str,
    unauthorized_statuses: tuple[int, ...] = (401, 403),
) -> object:
    """Validate the secret before connecting and expose only sanitized failures."""
    raw_token = bytes(secret)
    if not 16 <= len(raw_token) <= 8_192 or any(
        not 0x21 <= value <= 0x7E for value in raw_token
    ):
        raise InstallerProviderProbeError("unauthorized")
    token = raw_token.decode("ascii")
    try:
        with closing(connect(timeout_seconds)) as connection:
            connection.request(
                "GET",
                path,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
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
    if status in unauthorized_statuses:
        raise InstallerProviderProbeError("unauthorized")
    if status != 200:
        raise InstallerProviderProbeError("unreachable")
    if len(raw) > _MAX_RESPONSE_BYTES or not content_type.casefold().startswith(
        "application/json"
    ):
        raise InstallerProviderProbeError("invalid_response")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise InstallerProviderProbeError("invalid_response") from None

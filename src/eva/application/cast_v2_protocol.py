"""Cast V2 over pinned LAN sockets. Rust owns framing, validation and the receiver state machine."""

from __future__ import annotations

import socket
import ssl
import time
from typing import Any

from eva.adapters.local_tokenizer import native_text
from eva.application.home_proprioception import HomeProprioceptionManager, is_safe_lan_ipv4

_native = native_text()
NS_CONNECTION = _native.NS_CONNECTION
NS_HEARTBEAT = _native.NS_HEARTBEAT
NS_RECEIVER = _native.NS_RECEIVER
NS_MEDIA = _native.NS_MEDIA
NS_DASHCAST = _native.NS_DASHCAST
DEFAULT_MEDIA_RECEIVER_APP_ID = "CC1AD845"
DASHCAST_WEB_RECEIVER_APP_ID = _native.DASHCAST_WEB_RECEIVER_APP_ID
MAX_CAST_FRAME_BYTES = _native.MAX_CAST_FRAME_BYTES


def encode_cast_v2_frame(*, source_id: str, destination_id: str, namespace: str, payload: dict[str, Any]) -> bytes:
    return _native.cast_frame(source_id, destination_id, namespace, payload)


def decode_cast_v2_body(body: bytes) -> dict[str, Any]:
    return _native.cast_decode(body)


def validate_stage_cast_url(url: str) -> str:
    return _native.cast_url(url)


def _recv_exact(sock: ssl.SSLSocket, count: int, deadline: float) -> bytes:
    return _native.cast_receive(sock, count, deadline)


def query_or_launch_approved_cast_device(
    proprioception: HomeProprioceptionManager,
    *,
    device_id: str,
    stage_url: str | None = None,
    app_id: str | None = None,
    timeout_seconds: float = 6.5,
) -> dict[str, Any]:
    """Connect to an approved LAN Google Cast device on :8009, read receiver status, and optionally launch stage."""
    effective_app_id = app_id or (
        DASHCAST_WEB_RECEIVER_APP_ID if stage_url else DEFAULT_MEDIA_RECEIVER_APP_ID
    )
    dev, host = _native.cast_endpoint(proprioception.status(), device_id, effective_app_id, is_safe_lan_ipv4)
    clean_url = validate_stage_cast_url(stage_url) if stage_url else None

    deadline = time.monotonic() + max(0.2, float(timeout_seconds))

    # Google Cast devices use self-signed device TLS certificates on local LAN port 8009
    tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls_ctx.check_hostname = False
    tls_ctx.verify_mode = ssl.CERT_NONE

    conn_timeout = max(0.05, deadline - time.monotonic())
    with socket.create_connection((host, 8009), timeout=conn_timeout) as raw_sock:
        raw_sock.settimeout(max(0.05, deadline - time.monotonic()))
        with tls_ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
            tls_sock.settimeout(max(0.05, deadline - time.monotonic()))
            return _native.cast_session(tls_sock, deadline, dev, device_id, effective_app_id, clean_url)


__all__ = [
    "DASHCAST_WEB_RECEIVER_APP_ID",
    "DEFAULT_MEDIA_RECEIVER_APP_ID",
    "NS_DASHCAST",
    "decode_cast_v2_body",
    "encode_cast_v2_frame",
    "query_or_launch_approved_cast_device",
    "validate_stage_cast_url",
]

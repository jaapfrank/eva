"""Bound bursts before reading request bodies. No secrets or client addresses in counters."""
from collections import deque
import hmac
import time


class GatewayAccess:
    def __init__(self) -> None:
        self._windows: dict[str, deque[float]] = {}

    def check(self, headers, *, gateway: str, registration: str, allow_registration: bool) -> int:
        values = [value for key, value in headers if key.lower() == b"authorization"]
        header = values[0].strip() if len(values) == 1 else b""
        token = header[7:].strip() if header.startswith(b"Bearer ") else b""
        bucket = "denied"
        if token and hmac.compare_digest(token, gateway.encode()):
            bucket = "gateway"
        elif allow_registration and token and hmac.compare_digest(token, registration.encode()):
            bucket = "registration"
        # One event loop per gateway. Failed attempts never consume authorized capacity.
        window = self._windows.setdefault(bucket, deque())
        now = time.monotonic()
        while window and window[0] <= now - 1:
            window.popleft()
        if len(window) >= (64 if bucket == "gateway" else 16):
            return 429
        window.append(now)
        return 401 if bucket == "denied" else 200

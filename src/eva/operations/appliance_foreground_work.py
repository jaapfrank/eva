"""Content-free foreground activity for appliance maintenance and Stage."""
from __future__ import annotations

import threading
import time


class ApplianceForegroundWork:
    """Track independent work lifetimes, not the browser response lifetime."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._starts: dict[object, float] = {}

    def begin(self) -> object:
        handle = object()
        with self._lock:
            self._starts[handle] = time.monotonic()
        return handle

    def finish(self, handle: object) -> None:
        with self._lock:
            self._starts.pop(handle, None)

    def age(self, *, recent_only: bool = False) -> float | None:
        with self._lock:
            now = time.monotonic()
            ages = [max(0.0, now - started) for started in self._starts.values()]
        return max((age for age in ages if not recent_only or age < 45.0), default=None)

    def wait(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while self.age(recent_only=True) is not None and time.monotonic() < deadline:
            time.sleep(0.25)

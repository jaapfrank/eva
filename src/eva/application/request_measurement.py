"""Ephemeral comparisons of offered tools within a single run. No persistent identity."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
import json
from secrets import randbits
from time import monotonic
from typing import Any, Iterator


@dataclass
class _Series:
    group: int = field(default_factory=lambda: randbits(53))
    phase: int = 0
    request: int = 0
    completed: int = 0
    previous: tuple[bytes, ...] | None = None


_current: ContextVar[_Series | None] = ContextVar("request_series", default=None)


@dataclass
class _Phase:
    index: int
    started: float
    requests: int = 0
    startup: dict[str, int] | None = None


_phase: ContextVar[_Phase | None] = ContextVar("request_phase", default=None)


def _emit(event: str, series: _Series, **counts: int) -> None:
    try:
        print(json.dumps(dict(event=event, request_group=series.group, **counts)), flush=True)
    except (OSError, ValueError):
        pass


@contextmanager
def request_series(*, conversation: bool = False) -> Iterator[None]:
    series = _Series()
    token = _current.set(series)
    outer = _phase.set(None)
    try:
        yield
        if conversation and series.request:
            _emit("eva_model_turn", series, requests=series.request, completed_phases=series.completed)
    finally:
        _phase.reset(outer)
        _current.reset(token)


@contextmanager
def request_phase() -> Iterator[None]:
    series = _current.get() or _Series()
    phase = _Phase(series.phase, monotonic())
    series.phase += 1
    token = _current.set(series)
    outer = _phase.set(phase)
    completed = 0
    try:
        yield
        completed = 1
    finally:
        _phase.reset(outer)
        _current.reset(token)
        if phase.requests:
            series.completed += completed
            _emit("eva_model_phase", series, phase_index=phase.index, requests=phase.requests,
                  completed=completed, duration_ms=round((monotonic() - phase.started) * 1000),
                  **(phase.startup or {}))


def first_sdk_admission(checked: float, opening: float, ready: float) -> None:
    """Keep only elapsed milliseconds to the first journal admission, also on retry."""
    phase = _phase.get()
    if phase is None or phase.startup is not None:
        return
    phase.startup = {
        "phase_checks_ms": round((checked - phase.started) * 1000),
        "attempt_setup_ms": round((opening - checked) * 1000),
        "provider_open_ms": round((ready - opening) * 1000),
        "journal_admission_ms": round((monotonic() - ready) * 1000),
    }


def _digest(value: object) -> bytes:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).digest()


def _tools(tools: list[Any]) -> Iterator[dict[str, Any]]:
    for tool in tools:
        if isinstance(tool, dict):
            if tool.get("type") == "namespace" and isinstance(tool.get("tools"), list):
                yield from _tools(tool["tools"])
            else:
                yield tool


@dataclass(frozen=True, slots=True)
class RequestShape:
    model: str | None
    instruction_characters: int | None
    tool_count: int
    digests: tuple[bytes, ...]

    @staticmethod
    def allowed_model(value: object) -> str | None:
        if isinstance(value, str) and value in (
            "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-6-sol",
            "gpt-6-luna", "gpt-6.2-sol", "gpt-6.2-luna", "gpt-5.4-mini",
        ):
            return value
        return None

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> RequestShape:
        instructions = body.get("instructions")
        tools = body.get("tools") or []
        catalog = list(_tools(tools))
        names = [_digest((t.get("type"), t.get("name"))).hex() for t in catalog]
        return cls(cls.allowed_model(body.get("model")), len(instructions) if type(instructions) is str else None,
                   len(catalog), (_digest(tools), _digest(sorted(names)), _digest(names)))


class RequestMeasurement:
    """Snapshot just the counters at dispatch. Never keep the body or publish its digests."""

    def __init__(self, body: dict[str, Any] | RequestShape, *, route: str) -> None:
        series = _current.get() or _Series()
        series.request += 1
        phase = _phase.get()
        if phase is not None:
            phase.requests += 1
        shape = body if isinstance(body, RequestShape) else RequestShape.from_body(body)
        current = shape.digests
        previous, series.previous = series.previous, current
        self.fields: dict[str, Any] = {
            "request_group": series.group,
            "request_index": series.request,
            "phase_index": phase.index if phase is not None else max(0, series.phase - 1),
            "route": route if route in ("sdk", "direct", "research") else None,
            "model": shape.model,
            "instruction_characters": shape.instruction_characters,
            "tool_count": shape.tool_count,
            "tools_changed": None if previous is None else int(current[0] != previous[0]),
            "tool_set_changed": None if previous is None else int(current[1] != previous[1]),
            "tool_order_changed": (None if previous is None or current[1] != previous[1]
                                   else int(current[2] != previous[2])),
            "input_tokens": None, "output_tokens": None, "cached_input_tokens": None,
            # The Codex receipt does not establish a write or the lifetime of a cache entry.
            "cache_write_tokens": None, "cache_lifetime_seconds": None,
        }
        self._start = monotonic()
        self._duration: int | None = None

    def finish(self) -> None:
        if self._duration is None:
            self._duration = round((monotonic() - self._start) * 1000)

    def usage(self, incoming: int, outgoing: int, cached: Any) -> None:
        self.fields.update(input_tokens=incoming, output_tokens=outgoing,
                           cached_input_tokens=cached if type(cached) is int and 0 <= cached <= incoming else None)

    def observation(self) -> dict[str, Any]:
        return {**self.fields, "duration_ms": self._duration}

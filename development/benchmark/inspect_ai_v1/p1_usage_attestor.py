"""Fixed benchmark fixture for the dependency-isolated Hindsight image.

The three definitions below are from Eva's frozen provider at bd20df8e.
Compare the supplied source as data only. Require the exact definitions
(including decorators) as well as the independently supplied file digest.
"""
import ast
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

FailureCategory = str

# Preserve the pinned provider AST. Its __post_init__ rejects missing and invalid
# counts at runtime, so the three nullable JSON reads below are intentional.


class CodexProviderError(RuntimeError):
    """A provider failure whose message is safe to expose to product code."""

    def __init__(self, category: FailureCategory) -> None:
        self.category = category
        super().__init__(f"Codex provider {category.replace('_', ' ')}")


@dataclass(frozen=True, slots=True)
class RawUsageAttestation:
    """Usage read from the unique raw ``response.completed`` SSE event."""

    input_tokens: int
    output_tokens: int
    total_tokens: int

    def __post_init__(self) -> None:
        values = (self.input_tokens, self.output_tokens, self.total_tokens)
        if any(type(value) is not int or value < 0 for value in values):
            raise ValueError("raw provider usage is invalid")
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("raw provider usage total is incoherent")


class _RawSseUsageAttestor:
    """Incrementally retain only enough raw SSE to attest terminal usage."""

    def __init__(self) -> None:
        self._pending = bytearray()
        self._terminal: RawUsageAttestation | None = None
        self._completed = False
        self.event_counts = dict.fromkeys(("sse_events", "text_deltas", "tool_argument_deltas", "reasoning_deltas", "completed_events"), 0)  # type: dict[str, int]

    def feed(self, chunk: bytes) -> None:
        self._pending.extend(chunk)
        while True:
            newline = self._pending.find(b"\n")
            if newline < 0:
                return
            raw = bytes(self._pending[:newline]).rstrip(b"\r")
            del self._pending[: newline + 1]
            self._line(raw)

    def finish(self) -> RawUsageAttestation:
        if self._pending:
            raw = bytes(self._pending).rstrip(b"\r")
            self._pending.clear()
            self._line(raw)
        if not self._completed or self._terminal is None:
            raise CodexProviderError("protocol")
        return self._terminal

    @property
    def terminal(self) -> RawUsageAttestation | None:
        """Return the completed receipt as soon as its whole SSE line was read."""

        return self._terminal

    def _line(self, raw: bytes) -> None:
        if not raw.startswith(b"data: "):
            return
        payload = raw[6:]
        if payload == b"[DONE]":
            return
        if self._completed:
            raise CodexProviderError("protocol")
        try:
            event = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CodexProviderError("protocol") from error
        if not isinstance(event, dict):
            raise CodexProviderError("protocol")
        kind = event.get("type")
        # Fixed counters only: never retain content, tool names or upstream labels.
        self.event_counts["sse_events"] += 1
        counter = {
            "response.output_text.delta": "text_deltas",
            "response.function_call_arguments.delta": "tool_argument_deltas",
            "response.reasoning_text.delta": "reasoning_deltas",
            "response.reasoning_summary_text.delta": "reasoning_deltas",
            "response.completed": "completed_events",
        }.get(kind) if isinstance(kind, str) else None
        if counter is not None:
            self.event_counts[counter] += 1
        if kind == "error" or kind in {
            "response.cancelled",
            "response.failed",
            "response.incomplete",
        }:
            raise CodexProviderError("protocol")
        if kind != "response.completed":
            return
        if self._terminal is not None:
            raise CodexProviderError("protocol")
        response = event.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if (
            not isinstance(response, dict)
            or response.get("status") != "completed"
            or response.get("error") is not None
            or not isinstance(usage, dict)
        ):
            raise CodexProviderError("protocol")
        try:
            self._terminal = RawUsageAttestation(
                input_tokens=usage.get("input_tokens"),  # pyright: ignore[reportArgumentType]
                output_tokens=usage.get("output_tokens"),  # pyright: ignore[reportArgumentType]
                total_tokens=usage.get("total_tokens"),  # pyright: ignore[reportArgumentType]
            )
        except (TypeError, ValueError) as error:
            raise CodexProviderError("protocol") from error
        self._completed = True


def _definitions(raw):
    names = {"CodexProviderError", "RawUsageAttestation", "_RawSseUsageAttestor"}
    return [ast.dump(node) for node in ast.parse(raw).body
            if isinstance(node, ast.ClassDef) and node.name in names]


def load_attestor(source, expected):
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Unexpected Eva provider digest")
    if _definitions(raw) == _definitions(Path(__file__).read_bytes()):
        return _RawSseUsageAttestor
    # In a full Eva installation use only the installed provider, and only
    # when the supplied source is byte-for-byte identical to it.
    from eva.adapters.model import openai_codex_provider
    if Path(openai_codex_provider.__file__).read_bytes() != raw:
        raise ValueError("Unsupported Eva provider source")
    return openai_codex_provider._RawSseUsageAttestor

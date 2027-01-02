"""Read the terminal Core reply shared by the Wizard's conversation consumers."""

from collections.abc import Iterator
from dataclasses import dataclass

from eva.adapters.local_tokenizer import native_text


@dataclass(frozen=True)
class CoreReply:
    text: str = ""
    provider: object = "actief"
    failed: bool = False
    error_code: object = None


class PublicFact(str):
    """Only the fixed public computation in Core may issue this marker."""


class PrivateTask(str):
    """Private, read-only status or neutral notice that the lookup failed."""


class RoomReading(str):
    """Source-checked room response, always subject to private playback checks."""


def spoken_result(text: str, provider: object) -> str:
    if provider in ("core:room-measurement", "core:room-unavailable"):
        return RoomReading(text)
    if provider == "core:private-task":
        return PrivateTask(text)
    return PublicFact(text) if provider == "core:public-computation" else text


PROVIDER_RATE_LIMITED = "provider_rate_limited"


def unconfirmed_reply_message(error_code: object = None, *, confirm_no_retry: bool = False) -> str:
    """Describe only a known public error, never an arbitrary provider detail."""
    return native_text().api_unconfirmed_message(error_code, confirm_no_retry)


def read_core_reply(
    status: int, stream: bytes | Iterator[bytes], *,
    allow_buffered: bool = False, replace_invalid_utf8: bool = True,
) -> CoreReply:
    """Ignore drafts and close the response as soon as its outcome is known."""
    try:
        if status != 200 or (isinstance(stream, bytes) and not allow_buffered):
            return CoreReply()
        lines = stream.splitlines() if isinstance(stream, bytes) else stream
        return CoreReply(*native_text().api_read_reply(lines, replace_invalid_utf8))
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()

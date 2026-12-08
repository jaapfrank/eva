"""Read the terminal Core reply shared by the Wizard's conversation consumers."""

from collections.abc import Iterator
from dataclasses import dataclass
import json


@dataclass(frozen=True)
class CoreReply:
    text: str = ""
    provider: object = "actief"
    failed: bool = False
    error_code: object = None
    silent: bool = False


def read_core_reply(
    status: int, stream: bytes | Iterator[bytes], *,
    allow_buffered: bool = False, replace_invalid_utf8: bool = True,
) -> CoreReply:
    """Ignore drafts and close the response as soon as its outcome is known."""
    try:
        if status != 200 or (isinstance(stream, bytes) and not allow_buffered):
            return CoreReply()
        lines = stream.splitlines() if isinstance(stream, bytes) else stream
        for line in lines:
            try:
                payload = line.decode("utf-8", errors="replace") if replace_invalid_utf8 else line
                event = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("contract") == "EvaTextStreamError/v1":
                return CoreReply(failed=True, error_code=event.get("code"))
            if event.get("contract") == "EvaInternalGroundedReply/v1":
                text = event.get("text")
                return CoreReply(text=text.strip() if isinstance(text, str) else "",
                                 provider=event.get("provider", "actief"),
                                 silent=event.get("response_mode") == "silent")
        return CoreReply()
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()

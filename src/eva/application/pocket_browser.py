"""Browser contract for explicitly confirming an already paired Pocket."""

from typing import Literal, Protocol

from eva.contracts.base import JsonValue


class PocketBrowserRejected(Exception):
    """Only coarse errors may travel back to the browser."""

    def __init__(
        self, state: Literal["re_pair", "unavailable", "conflict"], status_code: int,
    ) -> None:
        self.state = state
        self.status_code = status_code
        super().__init__(state)


class PocketBrowserPort(Protocol):
    def status(self, cookie: str | None) -> dict[str, JsonValue]: ...
    def begin(self, cookie: str | None) -> dict[str, JsonValue]: ...

"""Outbound AgentMail transport. Call only after a persisted owner approval."""

from __future__ import annotations

from eva.application.task_runtime import engine

import http.client
import json
import re
from base64 import b64encode
from dataclasses import dataclass, field
from email.headerregistry import Address  # noqa: F401 - native recipient parser
from urllib import error, parse, request
from uuid import UUID

from eva.adapters.connectors.agentmail import (
    AgentMailConfig,
    agentmail_opener,
)
from eva.contracts.canonical_json import decode_json_bytes


class AgentMailSubmissionUncertain(RuntimeError):
    """No trustworthy acceptance receipt; do not retry as a new submission."""


class AgentMailRejected(RuntimeError):
    """Provider explicitly refused delivery. Keep its private response out of logs."""

    def __init__(self, *, suppressed: bool):
        self.reason = "recipient_suppressed" if suppressed else "rejected"
        super().__init__(self.reason)


def _classify_denial(exc: error.HTTPError) -> AgentMailRejected | None:
    try:
        if exc.code != 403:
            return None
        obj = decode_json_bytes(exc.read(_MAX_RECEIPT + 1), maximum_bytes=_MAX_RECEIPT)
        suppressed = engine().mail_denial(obj)
        return None if suppressed is None else AgentMailRejected(suppressed=suppressed)
    except (ValueError, RecursionError, OSError, http.client.HTTPException):
        return None
    finally:
        exc.close()


# Reserve room for Base64, the approved body, and metadata in a 6 MB inline request.
MAX_ATTACHMENT_BYTES = 4 * 1024 * 1024
MAX_ATTACHMENTS = 5
_FILENAME = re.compile(r"[\w][\w .()\-]*\.[A-Za-z]+")


@dataclass(frozen=True, slots=True)
class OutboundAttachment:
    """One reviewed text document. Never resolve a path or a remote URL."""

    filename: str
    content_type: str
    content: bytes = field(repr=False)

    def __post_init__(self) -> None:
        engine().mail_attachment(self, _FILENAME, MAX_ATTACHMENT_BYTES)

    def as_payload(self) -> dict[str, str]:
        return {"filename": self.filename, "content_type": self.content_type,
                "content": b64encode(self.content).decode("ascii")}


@dataclass(frozen=True, slots=True)
class OutboundEmail:
    """Immutable content approved by the owner, for one explicit recipient."""

    recipient: str
    subject: str
    text: str
    reply_to_message_id: str | None = None
    attachments: tuple[OutboundAttachment, ...] = ()

    def __post_init__(self) -> None:
        engine().mail_outbound(globals(), self)


@dataclass(frozen=True, slots=True)
class AgentMailAcceptance:
    """Provider accepted the request; this is not a delivery receipt."""

    message_id: str
    thread_id: str


_MAX_RECEIPT = 8192


class AgentMailSendAdapter:
    def __init__(self, config: AgentMailConfig):
        self._config = config
        self._opener = agentmail_opener()

    @property
    def inbox_id(self) -> str:
        return self._config.inbox_id

    def submit(self, mail: OutboundEmail, approval_id: UUID) -> AgentMailAcceptance:
        endpoint = (
            self._config.base_url.rstrip("/") + "/inboxes/"
            + parse.quote(self.inbox_id, safe="@._+-") + "/messages/"
        )
        route, body = engine().mail_submission(mail, parse.quote)
        endpoint += route
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        outbound = request.Request(
            endpoint,
            data=payload,
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._config.api_key}",
                "Idempotency-Key": str(approval_id),
            },
        )
        try:
            with self._opener.open(outbound, timeout=self._config.request_timeout_seconds) as response:
                raw = response.read(_MAX_RECEIPT + 1)
        except error.HTTPError as exc:
            denial = _classify_denial(exc)
            if denial is not None:
                raise denial from None
            raise AgentMailSubmissionUncertain("No confirmed AgentMail receipt") from None
        except (error.URLError, OSError, http.client.HTTPException):
            raise AgentMailSubmissionUncertain("No confirmed AgentMail receipt") from None
        try:
            # A duplicate key could otherwise mask a contradictory message or thread ID.
            receipt = decode_json_bytes(raw, maximum_bytes=_MAX_RECEIPT)
        except (ValueError, RecursionError):
            raise AgentMailSubmissionUncertain("Invalid AgentMail receipt") from None
        return engine().mail_acceptance(globals(), receipt, mail.reply_to_message_id)

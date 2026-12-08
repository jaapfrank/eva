"""Outbound AgentMail transport. Call only after a persisted owner approval."""

from __future__ import annotations

from dataclasses import dataclass
from email.headerregistry import Address
import http.client
import json
import re
from urllib import error, parse, request
from uuid import UUID

from eva.adapters.connectors.agentmail import AgentMailConfig


class AgentMailSubmissionUncertain(RuntimeError):
    """No trustworthy acceptance receipt; do not retry as a new submission."""


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True, slots=True)
class OutboundEmail:
    """Immutable content approved by the owner, for one explicit recipient."""

    recipient: str
    subject: str
    text: str

    def __post_init__(self) -> None:
        if not (1 <= len(self.recipient) <= 254 and self.recipient.isascii()):
            raise ValueError("Invalid recipient address")
        try:
            address = Address(addr_spec=self.recipient)
        except (ValueError, TypeError) as exc:
            raise ValueError("Invalid recipient address") from exc
        if not address.domain or address.addr_spec != self.recipient:
            raise ValueError("Use one exact recipient address")
        if not 1 <= len(self.subject) <= 200 or any(ord(char) < 32 or ord(char) == 127 for char in self.subject):
            raise ValueError("Invalid e-mail subject")
        if not self.text.strip() or len(self.text.encode("utf-8")) > 16_000:
            raise ValueError("Invalid e-mail text")


@dataclass(frozen=True, slots=True)
class AgentMailAcceptance:
    """Provider accepted the request; this is not a delivery receipt."""

    message_id: str
    thread_id: str


_RECEIPT_ID = re.compile(r"[\x21-\x7e]{1,512}")
_MAX_RECEIPT = 8192


class AgentMailSendAdapter:
    def __init__(self, config: AgentMailConfig):
        self._config = config
        self._opener = request.build_opener(_NoRedirect())

    @property
    def inbox_id(self) -> str:
        return self._config.inbox_id

    def submit(self, mail: OutboundEmail, approval_id: UUID) -> AgentMailAcceptance:
        endpoint = (
            self._config.base_url.rstrip("/") + "/inboxes/"
            + parse.quote(self.inbox_id, safe="@._+-") + "/messages/send"
        )
        payload = json.dumps(
            {"to": [mail.recipient], "subject": mail.subject, "text": mail.text},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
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
        except (error.URLError, OSError, http.client.HTTPException):
            raise AgentMailSubmissionUncertain("No confirmed AgentMail receipt") from None
        if len(raw) > _MAX_RECEIPT:
            raise AgentMailSubmissionUncertain("Invalid AgentMail receipt")
        try:
            receipt = json.loads(raw)
        except (ValueError, RecursionError):
            raise AgentMailSubmissionUncertain("Invalid AgentMail receipt") from None
        if not isinstance(receipt, dict):
            raise AgentMailSubmissionUncertain("Invalid AgentMail receipt")
        message_id, thread_id = receipt.get("message_id"), receipt.get("thread_id")
        if (
            not isinstance(message_id, str)
            or not isinstance(thread_id, str)
            or not _RECEIPT_ID.fullmatch(message_id)
            or not _RECEIPT_ID.fullmatch(thread_id)
        ):
            raise AgentMailSubmissionUncertain("Invalid AgentMail receipt")
        return AgentMailAcceptance(message_id=message_id, thread_id=thread_id)

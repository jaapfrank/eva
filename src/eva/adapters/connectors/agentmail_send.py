"""Outbound AgentMail transport. Call only after a persisted owner approval."""

from __future__ import annotations

import http.client
import json
import re
from base64 import b64encode
from dataclasses import dataclass, field
from email.errors import HeaderParseError
from email.headerregistry import Address
from urllib import error, parse, request
from uuid import UUID

from eva.adapters.connectors.agentmail import (
    AgentMailConfig,
    agentmail_opener,
    valid_message_id,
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
        if (obj.get("code") != "message_rejected" or "message_id" in obj
                or obj.get("name") != "MessageRejectedError"):
            return None
        message = obj.get("message", "")
        return AgentMailRejected(suppressed=isinstance(message, str) and "suppressed by agentmail" in message.casefold())
    except (ValueError, RecursionError, OSError, http.client.HTTPException):
        return None
    finally:
        exc.close()


# Reserve room for Base64, the approved body, and metadata in a 6 MB inline request.
MAX_ATTACHMENT_BYTES = 4 * 1024 * 1024
MAX_ATTACHMENTS = 5
_TEXT_TYPES = {"txt": "text/plain", "md": "text/markdown"}
_FILENAME = re.compile(r"[\w][\w .()\-]*\.[A-Za-z]+")


@dataclass(frozen=True, slots=True)
class OutboundAttachment:
    """One reviewed text document. Never resolve a path or a remote URL."""

    filename: str
    content_type: str
    content: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if (not isinstance(self.filename, str) or len(self.filename) > 120
                or not _FILENAME.fullmatch(self.filename) or ".." in self.filename):
            raise ValueError("Invalid attachment filename")
        suffix = self.filename.rsplit(".", 1)[1].lower()
        if suffix not in _TEXT_TYPES or self.content_type != _TEXT_TYPES[suffix]:
            raise ValueError("Invalid attachment format")
        if not isinstance(self.content, bytes) or not 1 <= len(self.content) <= MAX_ATTACHMENT_BYTES:
            raise ValueError("Invalid attachment size")
        try:
            self.content.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Invalid UTF-8 attachment") from None
        if re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", self.content):
            raise ValueError("Invalid attachment text")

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
        if not (1 <= len(self.recipient) <= 254 and self.recipient.isascii()):
            raise ValueError("Invalid recipient address")
        try:
            address = Address(addr_spec=self.recipient)
        except (ValueError, TypeError, HeaderParseError) as exc:
            raise ValueError("Invalid recipient address") from exc
        if not address.domain or address.addr_spec != self.recipient:
            raise ValueError("Use one exact recipient address")
        if not 1 <= len(self.subject) <= 200 or any(ord(char) < 32 or ord(char) == 127 for char in self.subject):
            raise ValueError("Invalid e-mail subject")
        if not self.text.strip() or len(self.text.encode("utf-8")) > 16_000:
            raise ValueError("Invalid e-mail text")
        if self.reply_to_message_id is not None and not valid_message_id(self.reply_to_message_id):
            raise ValueError("Invalid AgentMail reply message ID")
        if (not isinstance(self.attachments, tuple) or len(self.attachments) > MAX_ATTACHMENTS
                or any(not isinstance(item, OutboundAttachment) for item in self.attachments)
                or len({item.filename.casefold() for item in self.attachments}) != len(self.attachments)
                or sum(len(item.content) for item in self.attachments) > MAX_ATTACHMENT_BYTES):
            raise ValueError("Invalid e-mail attachments")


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
        self._opener = agentmail_opener()

    @property
    def inbox_id(self) -> str:
        return self._config.inbox_id

    def submit(self, mail: OutboundEmail, approval_id: UUID) -> AgentMailAcceptance:
        endpoint = (
            self._config.base_url.rstrip("/") + "/inboxes/"
            + parse.quote(self.inbox_id, safe="@._+-") + "/messages/"
        )
        body: dict[str, object] = {"to": [mail.recipient], "text": mail.text}
        if mail.reply_to_message_id is None:
            endpoint += "send"
            body["subject"] = mail.subject
        else:
            # AgentMail derives the subject and threading headers from this exact message.
            endpoint += parse.quote(mail.reply_to_message_id, safe="@._:+-") + "/reply"
            body["reply_all"] = False
        if mail.attachments:
            body["attachments"] = [item.as_payload() for item in mail.attachments]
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
        message_id, thread_id = receipt.get("message_id"), receipt.get("thread_id")
        if (
            receipt.get("error") or receipt.get("ok", True) is not True
            or not isinstance(message_id, str)
            or not isinstance(thread_id, str)
            or message_id == mail.reply_to_message_id
            or not _RECEIPT_ID.fullmatch(message_id)
            or not _RECEIPT_ID.fullmatch(thread_id)
        ):
            raise AgentMailSubmissionUncertain("Invalid AgentMail receipt")
        return AgentMailAcceptance(message_id=message_id, thread_id=thread_id)

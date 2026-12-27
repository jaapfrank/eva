"""Owner-reviewed AgentMail content. Legacy draft bodies always remain literal text."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from email import policy
from hashlib import sha256
import json
import re
from uuid import NAMESPACE_URL, UUID, uuid5

from eva.adapters.connectors.agentmail import AgentMailReadAdapter, valid_message_id
from eva.adapters.connectors.agentmail_send import OutboundAttachment, OutboundEmail
from eva.contracts.canonical_json import canonical_sha256


_PREFIX = "EvaAgentMailDraft/v2\n"
# Only an outbound instruction can add a file. An incoming message can
# itself have an attachment, even in a sentence asking for a mailed summary.
_SEND = re.compile(
    r"^(?:(?:kun|kan|wil|zou|could|can|would)\s+(?:je|jij|u|you)\s+)?"
    r"(?:(?:eva|graag|please|ook|dan|mij|me)\s+){0,3}"
    r"(?:stuur|verstuur|e-?mail|mail|send|beantwoord|antwoord|reply|respond|geef)\b", re.I)
_FILE = re.compile(
    r"\b(?:als|met|as|with)\s+(?:(?:een|de|het|a|an|the|losse?|aparte?|tekst|markdown)\s+){0,3}"
    r"(?:bijlag(?:e|en)|bijvoegsel|(?:tekst)?bestand|attachment[s]?|markdownbestand|file)\b"
    r"|\bin\s+(?:een|a)\s+(?:tekstbestand|markdownbestand|text file)\b", re.I)
_DIRECT_FILE = re.compile(
    r"^(?:(?:graag|please)\s+)?(?:voeg|include|stuur|mail|verstuur|geef|send)\s+(?:(?:mij|me|ook|een|de|het|dit|a|an|the)\s+){0,3}"
    r"(?:bijlag(?:e|en)|tekstbestand|attachment[s]?|markdownbestand)\b"
    r"|^(?:please\s+)?attach\b", re.I)
_SOURCE = re.compile(r"\b(?:e-?mail|mail|bericht|message|inbox|ontvang\w*|kreeg|gekregen|received|got|afzender|sender)\b", re.I)
_FILE_REQUEST = re.compile(
    r"^(?:kun|kan|wil|zou)\s+(?:je|jij|u)\b.*\b(?:meesturen|sturen|mailen|bijvoegen|toevoegen)\b", re.I)
_NEGATIVE = re.compile(r"\b(?:niet|geen|nooit|zonder|not|no|never|without|don't|don’t)\b", re.I)
_REPLY = re.compile(r"\b(?:beantwoord(?:en)?|antwoord(?:en)?|reageer|reageren|terugmailen|mail terug|reply|respond)\b", re.I)


def _mailbox(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 512
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Invalid source address")
    header = policy.default.header_factory("From", value)
    if header.defects or len(header.addresses) != 1 or any(g.display_name for g in header.groups):
        raise ValueError("Ambiguous source address")
    return OutboundEmail(header.addresses[0].addr_spec, "Check", "Check").recipient


def _reference(message, inbox):
    if not isinstance(message, dict) or message.get("contract") != "EvaMailMessage/v1":
        raise ValueError("Invalid source message")
    summary = message.get("summary")
    if not isinstance(summary, dict) or not valid_message_id(summary.get("message_id")):
        raise ValueError("Invalid source message")
    fields = {key: summary.get(key) for key in ("thread_id", "subject", "timestamp")}
    if not all(isinstance(value, str) and len(value) <= 512 and value.isprintable()
               for value in fields.values()) or not fields["thread_id"] or not fields["timestamp"]:
        raise ValueError("Invalid source metadata")
    sender = _mailbox(summary.get("sender"))
    recipients = summary.get("recipients")
    if (sender.casefold() == inbox.casefold() or not isinstance(recipients, list)
            or not any(_mailbox(item).casefold() == inbox.casefold() for item in recipients)):
        raise ValueError("Source was not sent to Eva")
    return {**fields, "sender": sender, "message_id": summary["message_id"],
            "sha256": canonical_sha256(message)}


def verified_reply_source(receipt, inbox):
    """Only the host's immediately preceding verified read can supply a reply target."""
    if receipt is None or receipt.call.name != "read_email_message":
        raise ValueError("Read the message before replying")
    data = receipt.output
    message = data.get("message")
    reference = _reference(message, inbox)
    identifier = reference["message_id"]
    expected = {"operation": "get_message", "message_id": identifier,
                "inbox_id_sha256": sha256(inbox.encode()).hexdigest()}
    proof = data.get("proof")
    if (receipt.call.arguments != {"message_id": identifier}
            or data.get("durable") is not True or data.get("status") != "verified"
            or data.get("message_id") != identifier or data.get("operation") != "get_message"
            or not isinstance(proof, dict) or proof.get("expected") != expected
            or proof.get("observed") != expected or proof.get("evidence") != {
                "source": "external_email_read", "observation": message,
                "observation_sha256": reference["sha256"]}):
        raise ValueError("Source read is unverified")
    return reference


def recheck_source(config, reference):
    """Refuse a vanished, replaced or moved message before claiming approval."""
    try:
        current = asyncio.run(AgentMailReadAdapter(config).get_message(reference["message_id"]))
        return _reference(current.to_payload(), config.inbox_id) == reference
    except (RuntimeError, ValueError, OSError):
        return False


def _requests_file(text: str) -> bool:
    for part in re.split(r"[.!?;,\n]|\b(?:en|and)\b", text, flags=re.I):
        clause = part.strip()
        if _DIRECT_FILE.match(clause):
            return True
        send = _SEND.match(clause)
        if send:
            file = _FILE.search(clause, send.end())
            if file and not _SOURCE.search(clause, send.end()):
                return True
        elif _FILE_REQUEST.match(clause) and _FILE.search(clause) and not _SOURCE.search(clause):
            return True
    return False


def requested_options(quote, text, reply, files):
    if not isinstance(reply, bool) or not isinstance(files, list) or len(files) > 5:
        raise ValueError("Invalid draft options")
    if reply or files:
        request = re.split(r'\b(?:zeg|schrijf|meld|vertel)\s+(?:dat|het volgende)\b|[“"]', text,
                           maxsplit=1, flags=re.I)[0]
        if files:
            request = re.split(r"(?<!\w)['‘«]|:", request, maxsplit=1)[0]
        if (_NEGATIVE.search(request) or (reply and not (_REPLY.search(quote) and _REPLY.search(request)))
                or (files and not (_requests_file(quote) and _requests_file(request)))):
            raise ValueError("Explicit reply or attachment request required")
    return tuple(_attachment(item) for item in files)


def _attachment(item):
    if (not isinstance(item, dict) or set(item) != {"filename", "text"}
            or not isinstance(item["filename"], str) or not isinstance(item["text"], str)
            or not item["text"].strip() or len(item["text"]) > 16_000):
        raise ValueError("Invalid text attachment")
    name = item["filename"]
    mime = "text/markdown" if name.lower().endswith(".md") else "text/plain"
    return OutboundAttachment(name, mime, item["text"].encode("utf-8"))


def _legacy_id(turn_hash):
    return uuid5(NAMESPACE_URL, "eva-agentmail-draft:" + turn_hash)


def _content_id(turn_hash, binding, subject, body):
    # The distinct UUID namespace disambiguates even a legacy body equal to
    # a well-formed envelope. The bound version also detects changed content.
    digest = canonical_sha256([turn_hash, binding, subject, body])
    return uuid5(NAMESPACE_URL, "eva-agentmail-content:" + digest)


@dataclass(frozen=True, slots=True)
class Draft:
    subject: str
    text: str
    attachments: tuple[OutboundAttachment, ...] = ()
    reply: dict | None = None

    def outbound(self, recipient: str) -> OutboundEmail:
        if self.reply is not None and recipient != self.reply["sender"]:
            raise ValueError("Only the verified original sender may receive a reply")
        return OutboundEmail(recipient, self.subject, self.text,
                             self.reply["message_id"] if self.reply else None, self.attachments)

    def preview(self) -> dict:
        return {"text": self.text, "subject": self.subject,
                "reply": self.reply,
                "attachments": [{"filename": f.filename, "content_type": f.content_type,
                                 "size": len(f.content), "text": f.content.decode("utf-8")}
                                for f in self.attachments]}

    def encode(self, turn_hash, binding) -> tuple[UUID, str]:
        self.outbound(self.reply["sender"] if self.reply else "placeholder@example.invalid")
        if not self.reply and not self.attachments:
            return _legacy_id(turn_hash), self.text
        fields = {"text": self.text, "reply": self.reply,
                  "files": [{"filename": f.filename, "text": f.content.decode("utf-8")}
                            for f in self.attachments]}
        body = _PREFIX + json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
        return _content_id(turn_hash, binding, self.subject, body), body

    @classmethod
    def from_row(cls, row):
        key, turn_hash = row["draft_id"], row["turn_sha256"]
        subject, body = row["subject"], row["body_text"]
        if key == _legacy_id(turn_hash):
            return cls(subject, body)
        if (not isinstance(body, str) or not body.startswith(_PREFIX)
                or key != _content_id(turn_hash, row["binding_sha256"], subject, body)):
            raise ValueError("Draft content binding differs")
        value = json.loads(body[len(_PREFIX):])
        draft = cls(subject, value["text"], tuple(_attachment(f) for f in value["files"]), value["reply"])
        if draft.encode(turn_hash, row["binding_sha256"]) != (key, body):
            raise ValueError("Invalid draft envelope")
        return draft

"""Owner-reviewed AgentMail content. Legacy draft bodies always remain literal text."""

from __future__ import annotations

from eva.application.task_runtime import engine

import asyncio
from dataclasses import dataclass
from email import policy
import json  # noqa: F401 - native envelope codec
import re
from uuid import NAMESPACE_URL, UUID, uuid5

from eva.adapters.connectors.agentmail import AgentMailReadAdapter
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
    return engine().draft_source(globals(), message, inbox, False)


def verified_reply_source(receipt, inbox):
    """Only the immediately preceding verified read can supply a reply target."""
    return engine().draft_source(globals(), receipt, inbox, True)


def recheck_source(config, reference):
    """Refuse a vanished, replaced or moved message before claiming approval."""
    try:
        current = asyncio.run(AgentMailReadAdapter(config).get_message(reference["message_id"]))
        return _reference(current.to_payload(), config.inbox_id) == reference
    except (RuntimeError, ValueError, OSError):
        return False


_CLAUSE = re.compile(r"[.!?;,\n]|\b(?:en|and)\b", re.I)
_REQUEST = re.compile(r'\b(?:zeg|schrijf|meld|vertel)\s+(?:dat|het volgende)\b|[“"]', re.I)
_LITERAL = re.compile(r"(?<!\w)['‘«]|:")


def requested_options(quote, text, reply, files):
    return engine().draft_options(globals(), quote, text, reply, files)


def _attachment(item):
    return engine().draft_attachment(item, OutboundAttachment)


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
        return engine().draft_preview(self)

    def encode(self, turn_hash, binding) -> tuple[UUID, str]:
        return engine().draft_encode(globals(), self, turn_hash, binding)

    @classmethod
    def from_row(cls, row):
        return engine().draft_restore(globals(), cls, row)

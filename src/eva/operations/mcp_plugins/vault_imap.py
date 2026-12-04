"""Bounded IMAP message reads and e-mail text projection for the approved mailbox."""

from __future__ import annotations

from email.header import decode_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default as email_policy
from html.parser import HTMLParser
import imaplib
import re
from typing import Any


_IMAP_MAX_MESSAGE_BYTES = 64 * 1024
_IMAP_MAX_BODY_CHARACTERS = 8_000
_IMAP_MAX_MATCHES = 8


class _MailHTMLText(HTMLParser):
    _BLOCKS = frozenset({"br", "div", "p", "li", "tr", "h1", "h2", "h3"})
    _HIDDEN = frozenset({"head", "script", "style", "template"})

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._HIDDEN:
            self._hidden_depth += 1
        elif not self._hidden_depth and tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN:
            self._hidden_depth = max(0, self._hidden_depth - 1)
        elif not self._hidden_depth and tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.parts.append(data)


def _mail_header(value: Any, limit: int) -> str:
    pieces = []
    for fragment, charset in decode_header(str(value or "")):
        if isinstance(fragment, bytes):
            try:
                pieces.append(fragment.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                pieces.append(fragment.decode("utf-8", errors="replace"))
        else:
            pieces.append(fragment)
    return " ".join("".join(pieces).split())[:limit]


def _mail_uid(value: Any) -> str:
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="strict")
    elif type(value) is int:
        value = str(value)
    if not isinstance(value, str) or re.fullmatch(r"[1-9][0-9]{0,9}", value) is None or int(value) > 4294967295:
        raise ValueError("Ongeldige IMAP-berichtverwijzing.")
    return value


def _mail_fetch_literal(rows: Any, uid: str) -> tuple[bytes, bytes]:
    if not isinstance(rows, (tuple, list)):
        raise ValueError("De mailbox gaf geen geldige berichttekst terug.")
    for i, row in enumerate(rows):
        if isinstance(row, tuple) and len(row) == 2 and isinstance(row[0], bytes) and isinstance(row[1], bytes):
            metadata = row[0]
            # IMAP servers can return UID and size after the literal.
            if i + 1 < len(rows) and isinstance(rows[i + 1], bytes) and rows[i + 1].startswith((b" ", b")")):
                metadata += rows[i + 1]
            match = re.search(rb"(?<![A-Z0-9_])UID ([0-9]+)(?=[^0-9]|$)", metadata, re.IGNORECASE)
            if match is not None and match[1] == uid.encode("ascii"):
                return metadata, row[1]
    raise ValueError("Het precieze bericht is niet teruggegeven door de mailbox.")


def _imap_search(cl: imaplib.IMAP4_SSL, *criteria: Any) -> list[str]:
    status, rows = cl.uid("search", *criteria)
    if status != "OK" or not rows or not isinstance(rows[0], bytes):
        raise ValueError("Zoeken in de mailbox is mislukt.")
    return [_mail_uid(uid) for uid in rows[0].split()]


def _imap_search_terms(query: Any) -> tuple[bytes, ...]:
    if not isinstance(query, str) or not query.strip() or len(query) > 160 or re.search(r"[\x00-\x1f\x7f]", query):
        raise ValueError("Geef een concrete zoekterm voor het e-mailonderwerp.")
    quoted = '"' + query.strip().replace("\\", "\\\\").replace('"', '\\"') + '"'
    return (b"CHARSET", b"UTF-8", b"SUBJECT", quoted.encode("utf-8"))


def _mail_body_from_prefix(raw: bytes) -> tuple[EmailMessage, str]:
    parsed = BytesParser(policy=email_policy).parsebytes(raw)
    part = parsed.get_body(preferencelist=("plain", "html"))
    if part is None:
        raise ValueError("De mailbox gaf geen leesbare berichttekst terug.")
    try:
        text = part.get_content(errors="replace")
    except LookupError:
        undecoded = part.get_payload(decode=True)
        text = undecoded.decode("utf-8", errors="replace") if isinstance(undecoded, bytes) else ""
    if not isinstance(text, str):
        raise ValueError("De mailbox gaf geen leesbare berichttekst terug.")
    if part.get_content_type() == "text/html":
        parser = _MailHTMLText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text).strip()
    if not text:
        raise ValueError("De mailbox gaf geen leesbare berichttekst terug.")
    return parsed, text

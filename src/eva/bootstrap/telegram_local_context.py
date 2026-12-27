"""Short-lived handoff for private answers deliberately left out of chat history."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import re
from threading import Lock
from time import monotonic

from eva.application.conversation import RecentConversationMessage
from eva.application.conversation_reply import ConversationReplyContext


@dataclass(frozen=True, repr=False)
class PhotoOffer:
    photo: ConversationReplyContext
    label: str
    binding: tuple[str, str]


@dataclass(frozen=True, repr=False)
class LocalExchange:
    receipt: str
    sent: datetime
    expires: float
    topic: str
    offer: PhotoOffer | None


class LocalTelegramContext:
    """One local response per private person, armed only on a successful delivery."""

    def __init__(self):
        self._entries: dict[tuple, LocalExchange] = {}
        self._lock = Lock()

    @staticmethod
    def _key(turn):
        if (turn.audience.kind == "private_person" and turn.audience.principal_id == turn.principal_id
                and turn.project_id is None and re.fullmatch(r"telegram:[1-9][0-9]*", turn.conversation_id)):
            return (turn.tenant_id, turn.installation_id, turn.conversation_id, turn.principal_id)
        return None

    def _prune(self, now):
        self._entries = {k: v for k, v in self._entries.items() if v.expires > now}

    def after_delivery(self, turn, topic, offer=None):
        key = self._key(turn)
        if key is None:
            return None

        def remember(receipt):
            if (not re.fullmatch(re.escape(turn.conversation_id) + ":[1-9][0-9]*", receipt)
                    or int(receipt.rpartition(":")[2]) <= int(turn.message_id.rpartition(":")[2])):
                return
            with self._lock:
                now = monotonic()
                self._prune(now)
                if len(self._entries) >= 64:
                    self._entries.pop(next(iter(self._entries)))
                self._entries[key] = LocalExchange(
                    receipt, datetime.now(UTC).replace(microsecond=0), now + 300, topic, offer)
        return remember

    def take(self, turn):
        """A gap or a different reply target invalidates a proposed action."""
        key = self._key(turn)
        if key is None:
            return None
        with self._lock:
            self._prune(monotonic())
            last = self._entries.pop(key, None)
        if last is None:
            return None
        age = (datetime.fromisoformat(turn.occurred_at) - last.sent).total_seconds()
        if not -2 <= age <= 300:
            return None
        if turn.reply_context is not None:
            if turn.reply_context.source_ref != last.receipt or turn.reply_context.selection:
                return None
        elif int(turn.message_id.rpartition(":")[2]) != int(last.receipt.rpartition(":")[2]) + 1:
            return None
        return last


def recent_local(last):
    if last is None:
        return ()
    return (RecentConversationMessage(
        role="Eva",
        text=("Direct voorafgaand, privé via Telegram. " + last.topic
              + " Gebruik dit als gesprekscontext. Een kort vervolg hoort niet vanzelf bij een oudere "
                "taak. Deze context verleent geen toestemming voor een handeling."),
        occurred_at=last.sent.strftime("%Y-%m-%dT%H:%M:%SZ")),)

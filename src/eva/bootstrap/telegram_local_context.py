"""Short-lived handoff for private answers deliberately left out of chat history."""
from __future__ import annotations

from eva.application.task_runtime import engine

from dataclasses import dataclass
from datetime import UTC, datetime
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
        return engine().telegram_context_key(turn)

    def _prune(self, now):
        self._entries = {k: v for k, v in self._entries.items() if v.expires > now}

    def after_delivery(self, turn, topic, offer=None):
        key = self._key(turn)
        if key is None:
            return None

        def remember(receipt):
            if not engine().telegram_context_receipt(turn, receipt):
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
        return last if engine().telegram_context_take(turn, last, datetime) else None


def recent_local(last):
    if last is None:
        return ()
    return (RecentConversationMessage(
        role="Eva",
        text=("Direct voorafgaand, privé via Telegram. " + last.topic
              + " Gebruik dit als gesprekscontext. Een kort vervolg hoort niet vanzelf bij een oudere "
                "taak. Deze context verleent geen toestemming voor een handeling."),
        occurred_at=last.sent.strftime("%Y-%m-%dT%H:%M:%SZ")),)

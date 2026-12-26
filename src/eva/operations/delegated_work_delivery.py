"""Return saved work through the existing runtime loop, without model calls."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from eva.adapters.connectors.telegram import TelegramProactiveDelivery
    from eva.adapters.postgres.delegated_work_delivery import PostgresDelegatedWorkDeliveryStore


def result_messages(work_id: str, output: str, outcome: str = "completed") -> tuple[str, ...]:
    """Keep the complete saved result, including sources, within transport bounds."""
    if not output.strip() or len(output.encode('utf-8')) > 65_536:
        raise ValueError('saved result is outside its contract')
    if not work_id.strip() or len(work_id) > 240:
        raise ValueError('work identity is outside its contract')
    # Telegram counts UTF-16 units. Reserving 1096 units covers the bounded
    # identity, part label and non-BMP characters without cutting code points.
    pieces: list[str] = []
    part: list[str] = []
    units = 0
    for character in output:
        size = 2 if ord(character) > 0xFFFF else 1
        if units + size > 3000:
            pieces.append(''.join(part))
            part, units = [], 0
        part.append(character)
        units += size
    if part:
        pieces.append(''.join(part))
    # Recipient, work identity, outcome and receipt remain bound internally.
    # A chat message is Eva's saved answer, not an operations envelope.
    return tuple(pieces)


class DelegatedWorkDeliveryWorker:
    def __init__(self, store: PostgresDelegatedWorkDeliveryStore,
                 delivery: TelegramProactiveDelivery, *,
                 clock: Callable[[], datetime] | None = None):
        self._store, self._delivery = store, delivery
        self._clock = clock or (lambda: datetime.now(UTC).replace(microsecond=0))

    def _record_receipt(self, claim, receipt: str) -> str:
        # A dropped commit response can mean rollback OR a durable acknowledgement.
        # Only repeat the idempotent store operation. The same claim and receipt
        # must match under lock, and the fresh clock still fences late writes.
        from sqlalchemy import exc

        retries = 2
        while True:
            try:
                status = self._store.acknowledge(claim, receipt, now=self._clock())
                return 'acknowledged' if status in ('acknowledged', 'already_recorded') else 'ambiguous'
            except (ConnectionError, TimeoutError, exc.OperationalError, exc.InterfaceError,
                    exc.DisconnectionError, exc.TimeoutError):
                if retries == 0:
                    raise
                retries -= 1

    def run_once(self, *, saved_document_work_id: str | None = None) -> str:
        claim = self._store.claim_next(now=self._clock(), saved_document_work_id=saved_document_work_id)
        if claim is None:
            return 'idle'
        try:
            artifact = getattr(claim, 'artifact_sha256', None)

            def authorize():
                return self._store.authorize_delivery(
                    claim.work_id, owner_principal_id=claim.owner_principal_id,
                    principal_binding_id=claim.principal_binding_id, artifact_sha256=artifact,
                )

            result = authorize()
            if result is None or result.operation_id != claim.operation_id:
                raise RuntimeError('delivery authorization changed')
            if artifact is not None:
                current = authorize()
                if current != result or self._clock() >= claim.deadline:
                    raise RuntimeError('delivery authorization expired or changed')
                receipt = self._delivery.deliver_document(
                    result.output, expected_chat_id=result.destination.chat_id,
                    reply_to_message_id=result.destination.telegram_message_id,
                )
                return self._record_receipt(claim, receipt)
            messages = result_messages(claim.work_id, result.output, result.outcome)
            for message in messages:
                # Every part rechecks authority; a changed pairing cannot receive
                # the remainder of a result belonging to the previous person.
                current = authorize()
                if (current is None or current != result or self._clock() >= claim.deadline):
                    raise RuntimeError('delivery authorization expired or changed')
                receipt = self._delivery.deliver_text(
                    message, expected_chat_id=result.destination.chat_id,
                    reply_to_message_id=result.destination.telegram_message_id,
                )
            # All parts have verified provider receipts. The final receipt closes
            # this result; a crash before this commit stays ambiguous, never replayed.
            return self._record_receipt(claim, receipt)
        except Exception as error:
            from sqlalchemy.exc import SQLAlchemyError
            try:
                self._store.mark_ambiguous(claim, type(error).__name__, now=self._clock())
            except (ValueError, ConnectionError, TimeoutError, SQLAlchemyError) as failure:
                # The claim can already be terminal (including claim_expired).
                # A conflict is never proof of this receipt. Leave the durable
                # fence intact and let the next pass process other deliveries.
                logging.getLogger(__name__).warning(
                    "Delivery disposition unavailable (%s)", type(failure).__name__)
            return 'ambiguous'

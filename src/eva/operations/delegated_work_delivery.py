"""Return saved work through the existing runtime loop, without model calls."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypeVar

from sqlalchemy import exc

from eva.application.task_runtime import engine

if TYPE_CHECKING:
    from eva.adapters.connectors.telegram import TelegramProactiveDelivery
    from eva.adapters.postgres.delegated_work_delivery import PostgresDelegatedWorkDeliveryStore


_Result = TypeVar("_Result")


def _retry_store(operation: Callable[[], _Result]) -> _Result:
    """Only for side-effect-free reads and idempotent writes of the same receipt."""
    retries = 2
    while True:
        try:
            return operation()
        except (ConnectionError, TimeoutError, exc.OperationalError, exc.InterfaceError,
                exc.DisconnectionError, exc.TimeoutError):
            if retries == 0:
                raise
            retries -= 1


def result_messages(work_id: str, output: str, outcome: str = "completed") -> tuple[str, ...]:
    """Keep the complete saved result, including sources, within transport bounds."""
    return engine().work_delivery_parts(work_id, output)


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
        status = _retry_store(lambda: self._store.acknowledge(claim, receipt, now=self._clock()))
        return 'acknowledged' if status in ('acknowledged', 'already_recorded') else 'ambiguous'

    def run_once(self, *, saved_document_work_id: str | None = None) -> str:
        claim = self._store.claim_next(now=self._clock(), saved_document_work_id=saved_document_work_id)
        if claim is None:
            return 'idle'
        try:
            artifact = getattr(claim, 'artifact_sha256', None)

            def authorize():
                if self._clock() >= claim.deadline:
                    raise RuntimeError('delivery authorization expired')
                return self._store.authorize_delivery(
                    claim.work_id, owner_principal_id=claim.owner_principal_id,
                    principal_binding_id=claim.principal_binding_id, artifact_sha256=artifact,
                )

            result = _retry_store(authorize)
            if result is None or result.operation_id != claim.operation_id:
                raise RuntimeError('delivery authorization changed')
            if artifact is None:
                messages = result_messages(claim.work_id, result.output, result.outcome)
                send = self._delivery.deliver_text
            else:
                messages = (result.output,)
                send = self._delivery.deliver_document
            for message in messages:
                # Every part rechecks authority; a changed pairing cannot receive
                # the remainder of a result belonging to the previous person.
                current = _retry_store(authorize)
                if current != result or self._clock() >= claim.deadline:
                    raise RuntimeError('delivery authorization expired or changed')
                receipt = send(
                    message, expected_chat_id=result.destination.chat_id,
                    reply_to_message_id=result.destination.telegram_message_id,
                )
            # All parts have verified provider receipts. The final receipt closes
            # this result; a crash before this commit stays ambiguous, never replayed.
            return self._record_receipt(claim, receipt)
        except Exception as error:
            try:
                self._store.mark_ambiguous(claim, type(error).__name__, now=self._clock())
            except (ValueError, ConnectionError, TimeoutError, exc.SQLAlchemyError) as failure:
                # The claim can already be terminal (including claim_expired).
                # A conflict is never proof of this receipt. Leave the durable
                # fence intact and let the next pass process other deliveries.
                logging.getLogger(__name__).warning(
                    "Delivery disposition unavailable (%s)", type(failure).__name__)
            return 'ambiguous'

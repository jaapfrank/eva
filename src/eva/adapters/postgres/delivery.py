"""Append-only PostgreSQL state for connector-neutral fan-out delivery."""

from __future__ import annotations

from eva.application.task_runtime import engine

from datetime import datetime
import hashlib

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    external_timeline_scope,
    PostgresOperationalTimeline, TimelineEvent,
)
from eva.application.delivery import (
    FanoutDeliveryError,
    FanoutDeliveryRequest,
    FanoutDeliveryResult,
    FanoutRecipientReceipt,
)
from eva.contracts.canonical_json import canonical_json_bytes


class PostgresFanoutDeliveryStore:
    prepare_checks_receipt = True

    def __init__(
        self, engine: sa.Engine, *, tenant_id: str, installation_id: str
    ) -> None:
        self._timeline = PostgresOperationalTimeline(
            engine,
            external_timeline_scope(
                tenant_id, installation_id, "fan-out store scope is required"
            ),
        )

    @staticmethod
    def _identity_thread_id(*, operation_id: str, requested_by: str) -> str:
        identity = {
            "operation_id": operation_id,
            "requested_by": requested_by,
        }
        return "fanout:" + hashlib.sha256(canonical_json_bytes(identity)).hexdigest()

    @classmethod
    def _thread_id(cls, request: FanoutDeliveryRequest) -> str:
        return cls._identity_thread_id(
            operation_id=request.operation_id, requested_by=request.requested_by
        )

    @staticmethod
    def _recipient_key(recipient: str) -> str:
        return hashlib.sha256(recipient.encode()).hexdigest()[:16]

    def admit(self, request: FanoutDeliveryRequest) -> str:
        thread_id = self._thread_id(request)
        try:
            self._timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"checkpoint:{thread_id}:admitted",
                occurred_at=request.created_at,
                data=request.to_payload(),
                event_type="FANOUT_DELIVERY_ADMITTED",
                phase="fanout_admitted",
                status="active",
                operation_id=request.operation_id,
            )
            return "admitted"
        except CheckpointConflict:
            durable = self._request(self._timeline.events(thread_id))
            if durable != request:
                raise FanoutDeliveryError("fan-out operation identity collision") from None
            return "already_admitted"

    def find(
        self, *, operation_id: str, requested_by: str
    ) -> FanoutDeliveryRequest | None:
        thread_id = self._identity_thread_id(
            operation_id=operation_id, requested_by=requested_by
        )
        events = self._timeline.events(thread_id)
        return self._request(events) if events else None

    @staticmethod
    def _request(events: tuple[TimelineEvent, ...]) -> FanoutDeliveryRequest:
        if not events or events[0].event_type != "FANOUT_DELIVERY_ADMITTED":
            raise FanoutDeliveryError("fan-out request does not exist")
        return FanoutDeliveryRequest.from_payload(events[0].payload.get("data"))

    def _history(self, request: FanoutDeliveryRequest):
        thread_id = self._thread_id(request)
        events = self._timeline.events(thread_id)
        if self._request(events) != request:
            raise FanoutDeliveryError("fan-out durable request differs")
        prepared, recorded = engine().fanout_index(
            request, events, FanoutRecipientReceipt, FanoutDeliveryError)
        return thread_id, events, prepared, recorded

    def result_for(
        self, request: FanoutDeliveryRequest, recipient: str
    ) -> FanoutRecipientReceipt | None:
        return self._history(request)[3].get(recipient)

    def _revision(self, thread_id: str, events: tuple[TimelineEvent, ...]) -> int:
        revision = self._timeline.load(thread_id).revision
        if revision != len(events):
            raise CheckpointConflict("fan-out history changed")
        return revision

    def _append_recipient(self, thread_id, events, request, recipient, stage, occurred_at, data):
        try:
            self._timeline.transition(
                thread_id=thread_id,
                expected_revision=self._revision(thread_id, events),
                checkpoint_id=f"checkpoint:{thread_id}:recipient-{self._recipient_key(recipient)}-{stage}",
                occurred_at=occurred_at, data=data,
                event_type=f"FANOUT_RECIPIENT_{stage.upper()}",
                phase=f"fanout_recipient_{stage}",
                status="active", operation_id=request.operation_id,
            )
        except CheckpointConflict as error:
            label = "preparation" if stage == "prepared" else "result"
            raise FanoutDeliveryError(f"fan-out {label} raced another worker") from error
        return stage

    def prepare(self, request: FanoutDeliveryRequest, recipient: str) -> str:
        thread_id, events, prepared, recorded = self._history(request)
        if recipient not in request.recipients:
            raise FanoutDeliveryError("fan-out recipient is outside request")
        if recipient in recorded:
            return "already_recorded"
        if recipient in prepared:
            return "already_prepared"
        data = {
            "idempotency_key": request.idempotency_key(recipient),
            "message_sha256": request.message_sha256,
            "recipient": recipient,
            "request_sha256": request.request_sha256,
        }
        now = datetime.now(tz=request.created_at.tzinfo).replace(microsecond=0)
        return self._append_recipient(thread_id, events, request, recipient, "prepared", now, data)

    def record(
        self, request: FanoutDeliveryRequest, receipt: FanoutRecipientReceipt
    ) -> str:
        thread_id, events, prepared, recorded = self._history(request)
        if not engine().fanout_matches(request, receipt, receipt.recipient):
            raise FanoutDeliveryError("fan-out receipt authority differs")
        existing = recorded.get(receipt.recipient)
        if existing is not None:
            if existing != receipt:
                raise FanoutDeliveryError("fan-out provider result changed")
            return "already_recorded"
        if receipt.recipient not in prepared:
            raise FanoutDeliveryError("fan-out recipient was not durably prepared")
        return self._append_recipient(thread_id, events, request, receipt.recipient,
                                      "recorded", receipt.observed_at, receipt.to_payload())

    def complete(self, request: FanoutDeliveryRequest) -> FanoutDeliveryResult:
        thread_id, events, prepared, recorded = self._history(request)
        if len(recorded) != len(request.recipients):
            raise FanoutDeliveryError("fan-out delivery is not complete")
        result = FanoutDeliveryResult(request, tuple(recorded[r] for r in request.recipients))
        completed = [event for event in events if event.event_type == "FANOUT_DELIVERY_COMPLETED"]
        if completed:
            if len(completed) != 1 or completed[0].payload.get("data") != (
                result.to_payload()
            ):
                raise FanoutDeliveryError("fan-out completion differs")
            return result
        self._timeline.transition(
            thread_id=thread_id,
            expected_revision=self._revision(thread_id, events),
            checkpoint_id=f"checkpoint:{thread_id}:completed",
            occurred_at=max(item.observed_at for item in result.receipts),
            data=result.to_payload(),
            event_type="FANOUT_DELIVERY_COMPLETED",
            phase="fanout_completed",
            status="completed",
            operation_id=request.operation_id,
        )
        return result


__all__ = ["PostgresFanoutDeliveryStore"]

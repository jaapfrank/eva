"""Connector-neutral fan-out delivery with idempotent provider readback."""

from __future__ import annotations

from eva.application.task_runtime import engine

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
from typing import Literal, Protocol

from eva.contracts.canonical_json import canonical_sha256


class FanoutDeliveryError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class FanoutDeliveryRequest:
    operation_id: str
    requested_by: str
    message: str
    recipients: tuple[str, ...]
    created_at: datetime

    def __post_init__(self) -> None:
        engine().fanout_validate(self, False, UTC)

    @property
    def message_sha256(self) -> str:
        return hashlib.sha256(self.message.encode()).hexdigest()

    @property
    def request_sha256(self) -> str:
        return canonical_sha256(self.to_payload())

    def idempotency_key(self, recipient: str) -> str:
        if recipient not in self.recipients:
            raise ValueError("fan-out recipient is outside the request")
        return "fanout:" + canonical_sha256(
            {
                "operation_id": self.operation_id,
                "recipient": recipient,
                "request_sha256": self.request_sha256,
            }
        )

    def to_payload(self) -> dict[str, object]:
        return engine().fanout_payload(self, False)

    @classmethod
    def from_payload(cls, raw: object) -> FanoutDeliveryRequest:
        return engine().fanout_parse(cls, raw, False, datetime, FanoutDeliveryError)


@dataclass(frozen=True, slots=True)
class FanoutRecipientReceipt:
    recipient: str
    idempotency_key: str
    message_sha256: str
    status: Literal["accepted", "rejected"]
    provider_receipt_id: str | None
    reason_code: str | None
    observed_at: datetime

    def __post_init__(self) -> None:
        engine().fanout_validate(self, True, UTC)

    @property
    def sha256(self) -> str:
        return canonical_sha256(self.to_payload())

    def to_payload(self) -> dict[str, object]:
        return engine().fanout_payload(self, True)

    @classmethod
    def from_payload(cls, raw: object) -> FanoutRecipientReceipt:
        return engine().fanout_parse(cls, raw, True, datetime, FanoutDeliveryError)


@dataclass(frozen=True, slots=True)
class FanoutDeliveryResult:
    request: FanoutDeliveryRequest
    receipts: tuple[FanoutRecipientReceipt, ...]

    def __post_init__(self) -> None:
        if len(self.receipts) != len(self.request.recipients) or not all(
            engine().fanout_matches(self.request, receipt, recipient)
            for receipt, recipient in zip(self.receipts, self.request.recipients)
        ):
            raise ValueError("fan-out result order or coverage differs")

    @property
    def accepted_count(self) -> int:
        return sum(item.status == "accepted" for item in self.receipts)

    @property
    def rejected_count(self) -> int:
        return sum(item.status == "rejected" for item in self.receipts)

    def to_payload(self) -> dict[str, object]:
        return engine().fanout_result(self.request, self.receipts)


class FanoutDeliverySinkPort(Protocol):
    async def readback(
        self, *, recipient: str, idempotency_key: str
    ) -> FanoutRecipientReceipt | None: ...

    async def deliver(
        self,
        *,
        recipient: str,
        message: str,
        message_sha256: str,
        idempotency_key: str,
    ) -> FanoutRecipientReceipt: ...


class FanoutDeliveryStorePort(Protocol):
    def admit(self, request: FanoutDeliveryRequest) -> str: ...

    def result_for(
        self, request: FanoutDeliveryRequest, recipient: str
    ) -> FanoutRecipientReceipt | None: ...

    def prepare(self, request: FanoutDeliveryRequest, recipient: str) -> str: ...

    def record(
        self, request: FanoutDeliveryRequest, receipt: FanoutRecipientReceipt
    ) -> str: ...

    def complete(self, request: FanoutDeliveryRequest) -> FanoutDeliveryResult: ...


class FanoutDeliveryWorker:
    def __init__(
        self, store: FanoutDeliveryStorePort, sink: FanoutDeliverySinkPort
    ) -> None:
        self._store = store
        self._sink = sink

    async def run(self, request: FanoutDeliveryRequest) -> FanoutDeliveryResult:
        self._store.admit(request)
        for recipient in request.recipients:
            if self._store.result_for(request, recipient) is not None:
                continue
            # A second worker may have settled this recipient since result_for.
            if self._store.prepare(request, recipient) == "already_recorded":
                continue
            key = request.idempotency_key(recipient)
            receipt = await self._sink.readback(
                recipient=recipient, idempotency_key=key
            )
            if receipt is None:
                receipt = await self._sink.deliver(
                    recipient=recipient,
                    message=request.message,
                    message_sha256=request.message_sha256,
                    idempotency_key=key,
                )
            if not engine().fanout_matches(request, receipt, recipient):
                raise FanoutDeliveryError("fan-out provider receipt differs")
            self._store.record(request, receipt)
        return self._store.complete(request)


__all__ = [
    "FanoutDeliveryError",
    "FanoutDeliveryRequest",
    "FanoutDeliveryResult",
    "FanoutDeliverySinkPort",
    "FanoutDeliveryStorePort",
    "FanoutDeliveryWorker",
    "FanoutRecipientReceipt",
]

"""Typed provenance after ordinary private day text becomes durable knowledge."""
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal

from eva.application.task_runtime import engine
from eva.application.memory_audience import MemoryAudience
from eva.contracts.canonical_json import canonical_sha256

CONTRACT = "EvaPrivateMemorySourceCompaction/v1"
NON_PRIVATE_DAY_PREFIXES = ("initiative-task:", "telegram:-", "household:")


def _utc(value):
    if not isinstance(value, str):
        raise ValueError("compaction timestamp must be canonical UTC")
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise ValueError("compaction timestamp must be canonical UTC")
    return parsed


def source_identity_sha256(data: dict) -> str:
    return canonical_sha256({key: value for key, value in data.items()
        if key not in {"content", "content_compaction"}})


@dataclass(frozen=True, slots=True)
class MemorySourceCompactionProof:
    contract: Literal["EvaPrivateMemorySourceCompaction/v1"]
    compacted_at: str
    queued_payload_sha256: str
    content_sha256: str
    source_payload_sha256: str
    ingress_payload_sha256: str
    ingress_text_sha256: str
    reply_payload_sha256: str
    reply_text_sha256: str
    cohort_manifest_sha256: str
    bank_id: str
    operation_id: str
    selected_fact_count: int
    disposition: Literal["retained", "not_selected"]
    receipt_sha256: str
    source_identity_sha256: str

    def __post_init__(self):
        engine().retention_compaction(self)

    def to_wire(self):
        return asdict(self)


def compaction_proof_from_data(data) -> MemorySourceCompactionProof:
    if not isinstance(data, dict):
        raise ValueError("compaction proof is malformed")
    try:
        return MemorySourceCompactionProof(**data)
    except TypeError as error:
        raise ValueError("compaction proof fields differ") from error


@dataclass(frozen=True, slots=True)
class CompactedPrivateMemorySource:
    tenant_id: str
    installation_id: str
    principal_id: str
    conversation_id: str
    document_id: str
    occurred_at: str
    source_ref: str
    evidence_ref: str
    privacy_class: Literal["public", "internal", "confidential", "restricted"]
    audience: MemoryAudience
    content_compaction: MemorySourceCompactionProof
    retention_until: str | None = None
    trust: Literal["direct_user"] = "direct_user"
    project_id: None = None
    retention_mode: Literal["dream"] = "dream"

    def __post_init__(self):
        engine().retention_document(self, True)


def compacted_private_memory_source_from_data(data) -> CompactedPrivateMemorySource:
    return engine().retention_source(data)

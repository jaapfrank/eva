"""Privacy-safe classification and proof-bound cleanup for historical memory timelines."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import re
from typing import Any, Iterator, Mapping

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from eva.application.task_runtime import engine as retention_engine
from eva.adapters.postgres.memory_outbox import (
    DurableMemoryRetentionJob,
    PostgresMemoryOutbox,
    conversation_memory_document_from_outbox_data,
)
from eva.adapters.postgres.operational_timeline import (
    CheckpointState,
    PostgresOperationalTimeline,
    TimelineEvent,
    TimelineScope,
    operational_checkpoints,
    operational_events,
)
from eva.adapters.postgres.people_memory_overview import PostgresPeopleMemoryOverview
from eva.application.memory import ConversationMemoryDocument, MemoryRetentionReceipt
from eva.contracts.canonical_json import canonical_sha256

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class VerifiedZeroSelectionProof:
    """Content-free native proof that a closed retain produced zero selected facts."""

    receipt: MemoryRetentionReceipt
    proof_sha256: str


@dataclass(frozen=True, slots=True)
class MemoryRemnantClassification:
    """Content-free audit snapshot of durable memory timelines and raw payload storage."""

    recorded_at: str
    cutoff_utc: str | None
    overview_flow: str
    overview_diagnostic: str | None
    total_retain_threads: int
    timeline_categories: dict[str, int]
    chronology_defects_by_reason: dict[str, int]
    chronology_defects_by_disposition: dict[str, int]
    isolated_by_disposition: dict[str, int]
    problem_source_summary: dict[str, int]
    raw_source_categories: dict[str, int]
    raw_source_bytes_by_category: dict[str, int]
    total_logical_raw_source_bytes: int
    dream_batch_summary: dict[str, int]
    protected_work_source_count: int
    isolatable_thread_prefixes: tuple[str, ...]
    unresolved_problem_thread_prefixes: tuple[str, ...]
    corrupt_thread_prefixes: tuple[str, ...]
    native_hindsight_summary: dict[str, object] | None = None

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "contract": "EvaMemoryRemnantClassification/v1",
            "contains_raw_content": False,
            "read_only": True,
            "recorded_at": self.recorded_at,
            "cutoff_utc": self.cutoff_utc,
            "overview": {
                "state": self.overview_flow,
                "diagnostic": self.overview_diagnostic,
            },
            "total_retain_threads": self.total_retain_threads,
            "timeline_categories": dict(self.timeline_categories),
            "chronology_defects_by_reason": dict(self.chronology_defects_by_reason),
            "chronology_defects_by_disposition": dict(self.chronology_defects_by_disposition),
            "isolated_by_disposition": dict(self.isolated_by_disposition),
            "problem_source_summary": dict(self.problem_source_summary),
            "raw_source_categories": dict(self.raw_source_categories),
            "raw_source_bytes_by_category": dict(self.raw_source_bytes_by_category),
            "total_logical_raw_source_bytes": self.total_logical_raw_source_bytes,
            "dream_batch_summary": dict(self.dream_batch_summary),
            "protected_work_source_count": self.protected_work_source_count,
            "isolatable_thread_prefixes": list(self.isolatable_thread_prefixes),
            "unresolved_problem_thread_prefixes": list(self.unresolved_problem_thread_prefixes),
            "corrupt_thread_prefixes": list(self.corrupt_thread_prefixes),
        }
        if self.native_hindsight_summary is not None:
            payload["native_hindsight"] = dict(self.native_hindsight_summary)
        return payload


@dataclass(frozen=True, slots=True)
class MemoryCleanupExecutionResult:
    """Content-free report of dry-run or applied historical memory cleanup."""

    applied: bool
    cutoff_utc: str
    executed_at: str
    reconciled_zero_threads: int
    isolated_chronology_threads: int
    isolated_by_disposition: dict[str, int]
    compacted_day_sources: int
    logical_raw_bytes_before: int
    logical_raw_bytes_after: int
    logical_raw_bytes_reduced: int
    before: MemoryRemnantClassification
    after: MemoryRemnantClassification

    def to_payload(self) -> dict[str, object]:
        return {
            "contract": "EvaMemoryChronologyCleanupResult/v1",
            "contains_raw_content": False,
            "applied": self.applied,
            "cutoff_utc": self.cutoff_utc,
            "executed_at": self.executed_at,
            "reconciled_zero_threads": self.reconciled_zero_threads,
            "isolated_chronology_threads": self.isolated_chronology_threads,
            "isolated_by_disposition": dict(self.isolated_by_disposition),
            "compacted_day_sources": self.compacted_day_sources,
            "logical_raw_bytes_before": self.logical_raw_bytes_before,
            "logical_raw_bytes_after": self.logical_raw_bytes_after,
            "logical_raw_bytes_reduced": self.logical_raw_bytes_reduced,
            "before": self.before.to_payload(),
            "after": self.after.to_payload(),
        }


def _require_utc_whole_second(value: datetime, name: str) -> None:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != UTC.utcoffset(value)
        or value.microsecond
    ):
        raise ValueError(f"{name} must be whole-second UTC")


def _thread_prefix(thread_id: str) -> str:
    if thread_id.startswith("memory-retain:"):
        return "memory-retain:" + thread_id.removeprefix("memory-retain:")[:16]
    return thread_id[:28]


def _read_all_scoped_threads_raw(
    engine: Engine,
    scope: TimelineScope,
    *,
    prefix: str,
) -> Iterator[tuple[CheckpointState, tuple[TimelineEvent, ...]]]:
    """Read scoped checkpoints and events in one read-only snapshot, including backwards clocks."""
    timeline = PostgresOperationalTimeline(engine, scope)
    c = operational_checkpoints.c
    e = operational_events.c
    with engine.connect() as connection:
        tx = connection.begin()
        try:
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            timeline.apply_scope(connection)
            # Two ordered server cursors share a snapshot. Do not retain all
            # raw conversations just to inspect one possibly damaged history.
            runtime = retention_engine()
            checkpoints = connection.execute(
                sa.select(operational_checkpoints).where(
                    c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                    c.thread_id.startswith(prefix),
                ).order_by(c.thread_id).execution_options(yield_per=64)
            )
            history = connection.execute(
                sa.select(operational_events).where(
                    e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                    e.thread_id.startswith(prefix),
                ).order_by(e.thread_id, e.sequence).execution_options(yield_per=16)
            )
            event = next(history, None)
            for row in checkpoints:
                events = []
                while event is not None and event.thread_id <= row.thread_id:
                    if event.thread_id == row.thread_id:
                        events.append(runtime.timeline_event(event))
                    event = next(history, None)
                yield runtime.timeline_state(row), tuple(events)
        finally:
            tx.rollback()


def _conversation_exchange_ready_set(
    engine: Engine,
    scope: TimelineScope,
    source_refs: set[str],
) -> set[str]:
    if not source_refs:
        return set()
    timeline = PostgresOperationalTimeline(engine, scope)
    e = operational_events.c
    c = operational_checkpoints.c
    thread_ids = tuple("conversation:" + ref for ref in sorted(source_refs))
    ready: set[str] = set()
    with engine.connect() as connection:
        tx = connection.begin()
        try:
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            timeline.apply_scope(connection)
            for offset in range(0, len(thread_ids), 256):
                chunk = thread_ids[offset:offset + 256]
                # Metadata only. Require exactly one ingress followed by one
                # committed reply, with both unredacted source fields present.
                data = e.payload["data"]
                query = sa.select(c.thread_id).select_from(operational_checkpoints.join(
                    operational_events, sa.and_(c.tenant_id == e.tenant_id,
                        c.installation_id == e.installation_id, c.thread_id == e.thread_id)
                )).where(
                    c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                    c.thread_id.in_(chunk), c.status == "completed",
                    c.phase.in_(("reply_committed", "memory_queued")),
                    e.event_type.in_(("INGRESS_COMMITTED", "REPLY_COMMITTED")),
                ).group_by(c.thread_id).having(
                    sa.func.count() == 2,
                    sa.func.min(e.sequence).filter(e.event_type == "INGRESS_COMMITTED")
                    < sa.func.min(e.sequence).filter(e.event_type == "REPLY_COMMITTED"),
                    sa.func.count().filter(sa.and_(
                        sa.func.jsonb_typeof(data) == "object", data.has_key("text"),
                        ~data.has_key("content_erasure"),
                    )) == 2,
                )
                ready.update(tid.removeprefix("conversation:") for tid in connection.scalars(query))
            return ready
        finally:
            tx.rollback()


def _inspect_native_hindsight(
    hindsight_engine: Engine,
    *,
    schema: str = "public",
    problem_sources: dict[str, str],
) -> tuple[dict[str, object], dict[str, VerifiedZeroSelectionProof]]:
    """Read-only inspection of Hindsight async_operations and problem-source unit/receipt state."""
    if not _SAFE_IDENT_RE.fullmatch(schema):
        raise ValueError("hindsight schema identifier is invalid")
    verified_zero_proofs: dict[str, VerifiedZeroSelectionProof] = {}
    problem_indexed_docs = 0
    problem_indexed_units = 0

    with hindsight_engine.connect() as connection:
        tx = connection.begin()
        try:
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            has_docs = bool(
                connection.scalar(
                    sa.text(
                        "SELECT EXISTS(SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema = :schema AND table_name = 'documents')"
                    ),
                    {"schema": schema},
                )
            )
            has_units = bool(
                connection.scalar(
                    sa.text(
                        "SELECT EXISTS(SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema = :schema AND table_name = 'memory_units')"
                    ),
                    {"schema": schema},
                )
            )
            doc_unit_counts: dict[str, int] = {}
            if problem_sources and has_docs:
                doc_ids = list(problem_sources)
                existing_docs = set(
                    connection.scalars(
                        sa.text(f"SELECT id FROM {schema}.documents WHERE id = ANY(:ids)"),
                        {"ids": doc_ids},
                    ).all()
                )
                problem_indexed_docs = len(existing_docs)
            if problem_sources and has_units:
                for row in connection.execute(
                    sa.text(
                        f"SELECT document_id, count(*)::int AS cnt "
                        f"FROM {schema}.memory_units WHERE document_id = ANY(:ids) "
                        f"GROUP BY document_id"
                    ),
                    {"ids": list(problem_sources)},
                ).all():
                    doc_unit_counts[str(row.document_id)] = int(row.cnt)
                problem_indexed_units = sum(doc_unit_counts.values())

            # Keep raw provider task bodies inside a small PostgreSQL cursor.
            # The Rust reducer resolves parents even when children arrive first.
            rows = connection.execute(sa.text(
                f"SELECT operation_id::text AS operation_id, bank_id, operation_type, "
                f"status, task_payload, result_metadata FROM {schema}.async_operations"
            ).execution_options(yield_per=8)).mappings()
            total_ops, payload_counts, payload_bytes, candidate_zero_matches = (
                retention_engine().retention_operations(rows, problem_sources, doc_unit_counts, has_units)
            )
        finally:
            tx.rollback()

    for doc_id, matches in candidate_zero_matches.items():
        unique = sorted(set(matches))
        if len(unique) == 1:
            bank_id, op_id, content_digest = unique[0]
            receipt = MemoryRetentionReceipt(
                bank_id=bank_id,
                document_id=doc_id,
                content_sha256=content_digest,
                disposition="not_selected",
                selected_fact_count=0,
                operation_id=op_id,
            )
            proof_sha = canonical_sha256({
                "contract": "EvaClosedNativeZeroSelectionProof/v1",
                "bank_id": bank_id,
                "document_id": doc_id,
                "content_sha256": content_digest,
                "operation_id": op_id,
                "selected_fact_count": 0,
            })
            verified_zero_proofs[doc_id] = VerifiedZeroSelectionProof(receipt=receipt, proof_sha256=proof_sha)

    summary: dict[str, object] = {
        "total_async_operations": total_ops,
        "payload_item_counts": dict(sorted(payload_counts.items())),
        "payload_item_raw_bytes": dict(sorted(payload_bytes.items())),
        "problem_sources_in_hindsight_documents": problem_indexed_docs,
        "problem_sources_in_hindsight_memory_units": problem_indexed_units,
        "verified_closed_zero_problem_sources": len(verified_zero_proofs),
    }
    return summary, verified_zero_proofs


def classify_memory_remnants(
    engine: Engine,
    *,
    tenant_id: str,
    installation_id: str,
    now: datetime,
    cutoff_utc: datetime | None = None,
    work_source_retention: Any = None,
    hindsight_engine: Engine | None = None,
    hindsight_schema: str = "public",
    verified_zero_receipts: Mapping[str, VerifiedZeroSelectionProof] | None = None,
) -> MemoryRemnantClassification:
    """Classify all memory-retain, memory-dream, and optional native Hindsight remnants read-only."""
    _require_utc_whole_second(now, "now")
    if cutoff_utc is not None:
        _require_utc_whole_second(cutoff_utc, "cutoff_utc")
    scope = TimelineScope.for_installation(tenant_id, installation_id)
    timeline = PostgresOperationalTimeline(engine, scope)
    overview = PostgresPeopleMemoryOverview(engine, tenant_id=tenant_id, installation_id=installation_id)
    overview_flow, overview_diagnostic = overview._memory_flow_status()

    protected_sources: frozenset[tuple[str, str, str]] = (
        frozenset()
        if work_source_retention is None
        else frozenset(work_source_retention.protected_sources(tenant_id, installation_id, now))
    )

    runtime = retention_engine()
    audit = runtime.RetentionAudit(
        (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT00:00:00Z"),
    )
    dream_summary: Counter[str] = Counter()
    for state, events in _read_all_scoped_threads_raw(engine, scope, prefix="memory-dream:"):
        dream_summary[f"{state.phase}:{state.status}"] += 1
        if not audit.dream(state, events, runtime.memory_dream_members):
            dream_summary["malformed_manifest"] += 1

    timeline_categories: Counter[str] = Counter()
    defects_by_reason: Counter[str] = Counter()
    defects_by_disposition: Counter[str] = Counter()
    isolated_by_disposition: Counter[str] = Counter()
    isolatable_prefixes: list[str] = []
    unresolved_problem_prefixes: list[str] = []
    corrupt_prefixes: list[str] = []
    problem_source_hashes: dict[str, str] = {}
    problem_thread_by_doc: dict[str, str] = {}

    total_retain_threads = 0
    for state, events in _read_all_scoped_threads_raw(engine, scope, prefix="memory-retain:"):
        total_retain_threads += 1
        t_prefix = _thread_prefix(state.thread_id)
        source = audit.retain(state, events, protected_sources)
        if source is None:
            timeline_categories["corrupt_or_unisolatable"] += 1
            corrupt_prefixes.append(t_prefix)
            continue
        doc_id, raw_content = source

        category, flow, validated = runtime.retention_evaluate(overview, timeline, state, events)
        if flow == "needs_help" and doc_id is not None and raw_content is not None:
            problem_source_hashes[doc_id] = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()
            problem_thread_by_doc[doc_id] = t_prefix
        if category in {"corrupt_or_unisolatable", "unresolved"}:
            timeline_categories["corrupt_or_unisolatable"] += 1
            corrupt_prefixes.append(t_prefix)
        elif category == "defect":
            defects_by_reason[validated.defect_code] += 1
            defects_by_disposition[flow] += 1
            if cutoff_utc is not None and events[0].occurred_at > cutoff_utc:
                timeline_categories["chronology_defect_post_cutoff_excluded"] += 1
            else:
                timeline_categories["chronology_defect_isolatable"] += 1
                isolatable_prefixes.append(t_prefix)
        else:
            timeline_categories[f"{category}:{flow}"] += 1
            if category == "isolated_historical":
                isolated = next(ev for ev in events if ev.event_type == "MEMORY_RETAIN_CHRONOLOGY_ISOLATED")
                isolation = isolated.payload["data"]
                if not isinstance(isolation, dict):
                    raise ValueError("isolated chronology receipt is malformed")
                isolated_by_disposition[str(isolation["terminal_disposition"])] += 1

    ready_exchanges = _conversation_exchange_ready_set(engine, scope, audit.exchanges())
    raw_categories, raw_bytes = audit.finish(ready_exchanges)
    explicit_zero_ids = runtime.retention_zero_proofs(
        verified_zero_receipts or {}, problem_source_hashes, VerifiedZeroSelectionProof,
    )
    native_summary: dict[str, object] | None = None
    hindsight_zero_proofs: dict[str, VerifiedZeroSelectionProof] = {}
    if hindsight_engine is not None:
        native_summary, hindsight_zero_proofs = _inspect_native_hindsight(
            hindsight_engine,
            schema=hindsight_schema,
            problem_sources=problem_source_hashes,
        )
    reconcilable_ids = (explicit_zero_ids | set(hindsight_zero_proofs)) & set(problem_source_hashes)
    for doc_id, t_prefix in sorted(problem_thread_by_doc.items(), key=lambda item: item[1]):
        if doc_id not in reconcilable_ids:
            unresolved_problem_prefixes.append(t_prefix)

    problem_summary = {
        "total_needs_help_sources": len(problem_source_hashes),
        "closed_zero_reconcilable": len(reconcilable_ids),
        "unresolved_keep_visible": len(problem_source_hashes) - len(reconcilable_ids),
    }

    return MemoryRemnantClassification(
        recorded_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        cutoff_utc=None if cutoff_utc is None else cutoff_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        overview_flow=overview_flow,
        overview_diagnostic=overview_diagnostic,
        total_retain_threads=total_retain_threads,
        timeline_categories=dict(sorted(timeline_categories.items())),
        chronology_defects_by_reason=dict(sorted(defects_by_reason.items())),
        chronology_defects_by_disposition=dict(sorted(defects_by_disposition.items())),
        isolated_by_disposition=dict(sorted(isolated_by_disposition.items())),
        problem_source_summary=problem_summary,
        raw_source_categories=dict(sorted(raw_categories.items())),
        raw_source_bytes_by_category=dict(sorted(raw_bytes.items())),
        total_logical_raw_source_bytes=sum(raw_bytes.values()),
        dream_batch_summary=dict(sorted(dream_summary.items())),
        protected_work_source_count=len(protected_sources),
        isolatable_thread_prefixes=tuple(isolatable_prefixes),
        unresolved_problem_thread_prefixes=tuple(unresolved_problem_prefixes),
        corrupt_thread_prefixes=tuple(corrupt_prefixes),
        native_hindsight_summary=native_summary,
    )


def build_chronology_isolation_proof_sha256(
    *,
    thread_id: str,
    defect_code: str,
    terminal_disposition: str,
    source_history_sha256: str,
    cutoff_utc: datetime,
) -> str:
    """Derive a deterministic, content-free isolation proof hash for one historical thread."""
    _require_utc_whole_second(cutoff_utc, "cutoff_utc")
    if not _SHA256_RE.fullmatch(source_history_sha256):
        raise ValueError("source_history_sha256 must be lowercase SHA-256")
    return canonical_sha256({
        "contract": "EvaHistoricalChronologyIsolationProof/v1",
        "cutoff_utc": cutoff_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "defect_code": defect_code,
        "source_history_sha256": source_history_sha256,
        "terminal_disposition": terminal_disposition,
        "thread_id": thread_id,
    })


def apply_verified_memory_cleanup(
    engine: Engine,
    *,
    tenant_id: str,
    installation_id: str,
    now: datetime,
    cutoff_utc: datetime,
    apply: bool = False,
    work_source_retention: Any = None,
    verified_zero_receipts: Mapping[str, VerifiedZeroSelectionProof] | None = None,
    hindsight_engine: Engine | None = None,
    hindsight_schema: str = "public",
    reconcile_verified_hindsight_zero: bool = False,
    compact_eligible_day_sources: bool = False,
    compaction_limit: int = 128,
) -> MemoryCleanupExecutionResult:
    """Plan or execute proof-bound reconciliation, chronology isolation, and day compaction."""
    _require_utc_whole_second(now, "now")
    _require_utc_whole_second(cutoff_utc, "cutoff_utc")
    if cutoff_utc > now:
        raise ValueError("cutoff_utc cannot exceed now")
    if type(apply) is not bool:
        raise ValueError("apply must be a boolean")

    before = classify_memory_remnants(
        engine,
        tenant_id=tenant_id,
        installation_id=installation_id,
        now=now,
        cutoff_utc=cutoff_utc,
        work_source_retention=work_source_retention,
        hindsight_engine=hindsight_engine,
        hindsight_schema=hindsight_schema,
        verified_zero_receipts=verified_zero_receipts,
    )
    if not apply:
        return MemoryCleanupExecutionResult(
            applied=False,
            cutoff_utc=cutoff_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            executed_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            reconciled_zero_threads=0,
            isolated_chronology_threads=0,
            isolated_by_disposition={},
            compacted_day_sources=0,
            logical_raw_bytes_before=before.total_logical_raw_source_bytes,
            logical_raw_bytes_after=before.total_logical_raw_source_bytes,
            logical_raw_bytes_reduced=0,
            before=before,
            after=before,
        )

    scope = TimelineScope.for_installation(tenant_id, installation_id)
    outbox = PostgresMemoryOutbox(
        engine,
        tenant_id=tenant_id,
        installation_id=installation_id,
        work_source_retention=work_source_retention,
    )
    overview = PostgresPeopleMemoryOverview(engine, tenant_id=tenant_id, installation_id=installation_id)

    zero_proofs: dict[str, VerifiedZeroSelectionProof] = dict(verified_zero_receipts or {})
    if reconcile_verified_hindsight_zero and hindsight_engine is not None:
        problem_hashes: dict[str, str] = {}
        for r_state, r_events in _read_all_scoped_threads_raw(engine, scope, prefix="memory-retain:"):
            if r_state.phase == "memory_needs_help" and r_events:
                qd = r_events[0].payload.get("data") if isinstance(r_events[0].payload, dict) else None
                if isinstance(qd, dict) and isinstance(qd.get("document_id"), str) and isinstance(qd.get("content"), str):
                    problem_hashes[qd["document_id"]] = hashlib.sha256(qd["content"].encode("utf-8")).hexdigest()
        _, discovered = _inspect_native_hindsight(
            hindsight_engine, schema=hindsight_schema, problem_sources=problem_hashes
        )
        for doc_id, proof in discovered.items():
            zero_proofs.setdefault(doc_id, proof)

    reconciled_count = 0
    isolated_count = 0
    isolated_dispositions: Counter[str] = Counter()
    compacted_count = 0

    runtime = retention_engine()
    with outbox.retention_guard():
        raw_threads = _read_all_scoped_threads_raw(engine, scope, prefix="memory-retain:")
        for state, events in raw_threads:
            if not events or events[0].occurred_at > cutoff_utc:
                continue
            category, disposition, validated = runtime.retention_evaluate(
                overview, outbox._timeline, state, events,
            )
            if category in {"isolated_historical", "corrupt_or_unisolatable"}:
                continue
            if category == "defect":
                proof_sha = build_chronology_isolation_proof_sha256(
                    thread_id=state.thread_id,
                    defect_code=validated.defect_code,
                    terminal_disposition=validated.terminal_disposition,
                    source_history_sha256=validated.source_history_sha256,
                    cutoff_utc=cutoff_utc,
                )
                state = outbox.isolate_historical_chronology(
                    state.thread_id,
                    proof_sha256=proof_sha,
                    now=now,
                    cutoff_utc=cutoff_utc,
                )
                events = outbox._timeline.events(state.thread_id)
                isolated_count += 1
                isolated_dispositions[disposition] += 1

            if (state.phase, state.status) in {
                ("memory_needs_help", "needs_help"),
                ("memory_retry", "failed"),
            }:
                qdata = events[0].payload.get("data") if isinstance(events[0].payload, dict) else None
                if not isinstance(qdata, dict) or "content_erasure" in qdata:
                    continue
                try:
                    doc = conversation_memory_document_from_outbox_data(qdata)
                except Exception:
                    continue
                if isinstance(doc, ConversationMemoryDocument) and doc.document_id in zero_proofs:
                    zproof = zero_proofs[doc.document_id]
                    outbox.reconcile_closed_retention(
                        DurableMemoryRetentionJob(doc, state),
                        zproof.receipt,
                        proof_sha256=zproof.proof_sha256,
                        now=now,
                    )
                    reconciled_count += 1

    if compact_eligible_day_sources:
        while True:
            batch_compacted = outbox.compact_day_sources(now=now, limit=min(max(1, compaction_limit), 128))
            compacted_count += len(batch_compacted)
            if len(batch_compacted) < min(max(1, compaction_limit), 128):
                break

    after = classify_memory_remnants(
        engine,
        tenant_id=tenant_id,
        installation_id=installation_id,
        now=now,
        cutoff_utc=cutoff_utc,
        work_source_retention=work_source_retention,
        hindsight_engine=hindsight_engine,
        hindsight_schema=hindsight_schema,
        verified_zero_receipts=verified_zero_receipts,
    )
    return MemoryCleanupExecutionResult(
        applied=True,
        cutoff_utc=cutoff_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        executed_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        reconciled_zero_threads=reconciled_count,
        isolated_chronology_threads=isolated_count,
        isolated_by_disposition=dict(sorted(isolated_dispositions.items())),
        compacted_day_sources=compacted_count,
        logical_raw_bytes_before=before.total_logical_raw_source_bytes,
        logical_raw_bytes_after=after.total_logical_raw_source_bytes,
        logical_raw_bytes_reduced=before.total_logical_raw_source_bytes - after.total_logical_raw_source_bytes,
        before=before,
        after=after,
    )


__all__ = [
    "MemoryCleanupExecutionResult",
    "MemoryRemnantClassification",
    "VerifiedZeroSelectionProof",
    "apply_verified_memory_cleanup",
    "build_chronology_isolation_proof_sha256",
    "classify_memory_remnants",
]

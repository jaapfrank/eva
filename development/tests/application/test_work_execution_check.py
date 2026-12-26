"""Synthetic task journal and private delivery identities. No transport or provider."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest

from eva.adapters.postgres.work_execution_check import _interrupted_before_dispatch, acknowledged_id
from eva.application.delegated_work_delivery import AuthorizedWorkDelivery, PrivateWorkDestination
from eva.application.work_failure_notice import delivery_outcome
from eva.contracts.canonical_json import canonical_sha256


def _row(sequence, event_type, data):
    payload = {"data": data}
    return SimpleNamespace(sequence=sequence, event_type=event_type, payload=payload,
                           payload_sha256=bytes.fromhex(canonical_sha256(payload)))


def _events():
    identity = {"execution_id": "work:sample", "source_ingress_sha256": "a" * 64,
                "source": {"principal_id": "telegram:42", "message_id": "telegram:42:11"}}
    return identity, [
        _row(1, "PROGRAM_STARTED", {**identity, "name": "run_tool_program", "call_id": "call:1"}),
        _row(2, "PROGRAM_SANDBOX_STARTED", {
            "round": 0, "source_sha256": "b" * 64, "input_sha256": "c" * 64}),
        _row(3, "PROGRAM_SANDBOX_RECORDED", {"round": 0, "report_sha256": "d" * 64, "elapsed_ms": 8}),
    ]


def test_only_the_complete_pre_dispatch_sequence_confirms_no_connector_call():
    identity, rows = _events()
    assert _interrupted_before_dispatch(rows, identity)
    assert not _interrupted_before_dispatch(rows[:2], identity)
    assert not _interrupted_before_dispatch(rows[1:], identity)
    assert not _interrupted_before_dispatch([rows[1], rows[0], rows[2]], identity)
    for event_type in ("PROGRAM_SUBCALL_REQUESTED", "PROGRAM_COMPLETED", "PROGRAM_SANDBOX_STARTED"):
        assert not _interrupted_before_dispatch([*rows, _row(4, event_type, {"index": 0})], identity)


@pytest.mark.parametrize("index", range(3))
def test_no_proof_for_a_missing_sequence_or_broken_event_hash(index):
    identity, rows = _events()
    row = rows[index]
    row.sequence += 1
    assert not _interrupted_before_dispatch(rows, identity)
    row.sequence -= 1
    row.payload["data"]["changed"] = True
    assert not _interrupted_before_dispatch(rows, identity)


@pytest.mark.parametrize(("index", "patch"), [
    (0, {"name": "use_connector_tool"}),
    (0, {"execution_id": "work:another"}),
    (0, {"source": {"principal_id": "telegram:43", "message_id": "telegram:43:11"}}),
    (0, {"source_ingress_sha256": "f" * 64}),
    (1, {"source_sha256": "abc"}),
    (1, {"input_sha256": None}),
    (1, {"round": False}),
    (2, {"round": 1}),
    (2, {"round": False}),
    (2, {"report_sha256": "z" * 64}),
])
def test_valid_hash_is_not_enough_for_mismatched_program_evidence(index, patch):
    identity, rows = _events()
    row = rows[index]
    rows[index] = _row(row.sequence, row.event_type, {**row.payload["data"], **patch})
    assert not _interrupted_before_dispatch(rows, identity)


def _delivery(repair=None):
    work = SimpleNamespace(
        title="  Controleer de planning  ", repair_notice=repair, state="ambiguous", error_code="internal_error",
        updated_at=datetime(2026, 8, 1, 12, 0, tzinfo=UTC), stop_requested_at=None,
        spec=SimpleNamespace(work_id="work:sample", sha256="d" * 64),
        execution_check="De lokale controle bereikte de koppeling niet.",
    )
    destination = PrivateWorkDestination(
        UUID(int=1), UUID(int=2), 42, "42", "tenant:test", "installation:test",
        "telegram:42", "telegram:42", "telegram:42:11",
    )
    result = delivery_outcome(work)
    assert result is not None
    authorized = AuthorizedWorkDelivery(
        destination, work.spec.work_id, work.spec.sha256, canonical_sha256({**result.to_payload()}),
        result.output, outcome=work.state,
    )
    return work, authorized


# Frozen operation IDs from f1164ffb for these synthetic fields. The earlier
# format omitted its title if a repair notice was available.
_OLD = "delegated-completion:4cfd0312c1a33081914cb9ddc13401710e46a7b917b7657d25846b870fcc23af"
_OLD_REPAIR = "delegated-completion:6721a5a39a6a8251050b710f745b98da73339f78641bfb7e0c7f9944729b619f"


@pytest.mark.parametrize(("repair", "expected", "other"), [(None, _OLD, _OLD_REPAIR), ("resumed", _OLD_REPAIR, _OLD)])
def test_history_accepts_current_and_exact_pre_change_acknowledgement_without_rewriting_it(repair, expected, other):
    work, current = _delivery(repair)
    original = current.operation_id
    assert original != expected
    assert acknowledged_id(work, current, original)
    assert acknowledged_id(work, current, expected)
    assert not acknowledged_id(work, current, other)
    assert current.operation_id == original
    assert work.execution_check in current.output


def test_legacy_id_does_not_transfer_across_work_destination_time_or_terminal_outcome():
    work, current = _delivery()
    assert not acknowledged_id(work, current, None)
    assert not acknowledged_id(work, current, _OLD[:-1] + "0")
    assert not acknowledged_id(work, replace(current, outcome="completed"), _OLD)
    assert not acknowledged_id(work, replace(current, work_id="work:other"), _OLD)
    assert not acknowledged_id(work, replace(current, spec_sha256="e" * 64), _OLD)
    assert not acknowledged_id(work, replace(current, artifact_sha256="f" * 64), _OLD)
    for destination in (replace(current.destination, principal_binding_id=UUID(int=3)),
                        replace(current.destination, origin_message_id="telegram:42:12")):
        assert not acknowledged_id(work, replace(current, destination=destination), _OLD)
    work.state = "failed"
    assert not acknowledged_id(work, current, _OLD)
    work.state = "ambiguous"
    work.updated_at += timedelta(seconds=1)
    assert not acknowledged_id(work, current, _OLD)

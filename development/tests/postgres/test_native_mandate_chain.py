"""Offline checks for exact admission, generation, replay, and source binding."""
from types import SimpleNamespace as Record

import pytest

from eva.adapters.postgres.initiative_execution import PostgresInitiativeAuthority
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import JsonValue, canonical_sha256


def chain():
    origin = Record(intent_id="personal-interest:test", claim_revision=2,
                    mandate_sha256="a" * 64, thread_id="intent:personal-interest:test")
    parent = "work:eva-initiative:test"
    spec = Record(origin=origin, work_id="work:resumed", sha256="d" * 64, generation=2,
                  parent_task_id=parent, source_ingress_sha256="b" * 64)
    first = {"intent_id": origin.intent_id, "spec_sha256": "c" * 64,
             "mandate_sha256": origin.mandate_sha256, "work_id": parent}
    second = {"intent_id": origin.intent_id, "spec_sha256": spec.sha256,
              "mandate_sha256": origin.mandate_sha256, "work_id": spec.work_id,
              "previous_work_id": parent, "previous_spec_sha256": first["spec_sha256"],
              "source_ingress_sha256": spec.source_ingress_sha256, "recovery_ingress_sha256": "e" * 64,
              "generation": 2, "recovery_kind": "explicit_private_owner_native_resume"}
    return spec, first, second


def admission(spec, data, sequence):
    payload = {"data": data}
    kind = "PERSONAL_INITIATIVE_WORK_ADMITTED" if sequence == 3 else "PERSONAL_INITIATIVE_WORK_RESUMED"
    return Record(payload=payload, payload_sha256=canonical_sha256(payload), event_type=kind,
                  thread_id=spec.origin.thread_id, sequence=sequence)


@pytest.mark.parametrize("changes", [
    {"generation": True}, {"generation": 3}, {"previous_spec_sha256": "f" * 64},
    {"previous_mandate_sha256": "c" * 64}, {"mandate_sha256": "f" * 64},
    {"recovery_kind": "unknown"}, {"recovery_kind": "host_unstarted_profile_refresh"},
    {"recovery_kind": "host_certified_prepare_recovery"}, {"source_ingress_sha256": "a" * 64},
])
def test_legacy_same_mandate_resume_cannot_use_another_proof(changes):
    spec, first, second = chain()
    root = admission(spec, first, 3)
    resume = admission(spec, second, 5)
    check = PostgresInitiativeAuthority._work_admission
    assert check((root, resume), spec) is resume
    assert check((root, admission(spec, dict(second, **changes), 5)), spec) is None
    resume.thread_id = "intent:other"
    assert check((root, resume), spec) is None


def test_unstarted_recovery_requires_exact_host_metadata_and_payload_hash():
    spec, first, second = chain()
    second.update(recovery_kind="host_unstarted_profile_refresh",
                  previous_mandate_sha256=spec.origin.mandate_sha256,
                  unstarted_evidence_sha256=canonical_sha256({
                      "work_id": first["work_id"], "spec_sha256": first["spec_sha256"],
                      "claim_count": 0, "call_id": None, "call_started_at": None,
                      "error_code": "unstarted_profile_superseded"}))
    root = admission(spec, first, 3)
    resume = admission(spec, second, 5)
    assert PostgresInitiativeAuthority._work_admission((root, resume), spec) is resume
    resume.payload_sha256 = "0" * 64
    assert PostgresInitiativeAuthority._work_admission((root, resume), spec) is None


def test_execution_binding_and_outcomes_keep_legacy_identifiers_and_canonical_payloads():
    spec, _, _ = chain()
    fields: dict[str, JsonValue] = {"principal_id": "owner", "conversation_id": "initiative-task:test",
              "message_id": "initiative-execute:test", "text": "Résumé", "occurred_at": "2026-09-10T12:00:00Z"}
    thread, data = engine().mandate_execution_binding(spec.origin, Record(**fields), spec.origin.mandate_sha256)
    assert thread == "initiative-execution:test"
    assert data == {"intent_id": spec.origin.intent_id, "origin": "eva_initiative",
                    "mandate_sha256": spec.origin.mandate_sha256, "turn_sha256": canonical_sha256(fields)}
    checkpoint, blocked = engine().mandate_outcome(spec, "needs_help", None, None, False, "unconfirmed")
    assert checkpoint == spec.origin.thread_id + ":digital-outcome:" + spec.work_id
    assert blocked["delegated_usage"] is None and "content" not in blocked
    spec.generation = 1
    assert engine().mandate_outcome(spec, "needs_help", None, None, False, "unconfirmed")[0] == (
        spec.origin.thread_id + ":digital-outcome")

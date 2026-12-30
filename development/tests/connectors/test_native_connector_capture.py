"""Authenticated retained connector pages and their local selection receipts."""
import base64
import hashlib
from types import SimpleNamespace

import pytest

from eva.adapters.postgres.connector_results import check_selection_slot
from eva.application.connector_receipts import READER_PREFIX
from eva.application.conversation import ConversationConflict
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import JsonValue, canonical_sha256


IDENTIFIER = "a" * 64
DIGEST = "b" * 64
READER = READER_PREFIX + IDENTIFIER + ":" + DIGEST


def _slot():
    return {"thread_id": "tool:id", "operation_id": "id", "current_operation": "id",
            "revision": 1, "phase": "selection_admitted", "status": "active",
            "payload": {"data": {"step_index": 1, "owner": "owner", "action_name": "use_connector_tool",
                                 "action_call_id": "local", "action_arguments": {
                                     "tool_id": READER, "arguments_json": "{}"}}}}


def _finish(row, output):
    final: dict[str, JsonValue] = {"data": {"receipt_output": output}}
    row.update(revision=2, phase="selection_completed", status="completed",
               final_type="CONNECTOR_SELECTION_COMPLETED", final_payload=final,
               final_sha256=bytes.fromhex(canonical_sha256(final)))


def _check(row):
    check_selection_slot(row, "owner", {"tool:id": 1})


def test_pending_and_rejected_slots_remain_local():
    slot = _slot()
    _check(slot)
    _finish(slot, {"status": "selection_invalid", "source": "stored_connector_result",
                   "external_state_verified": False})
    _check(slot)
    slot["final_payload"]["data"]["receipt_output"]["status"] = "verified"
    with pytest.raises(ConversationConflict, match="completion differs"):
        _check(slot)


@pytest.mark.parametrize("bad", [{"step_index": True}, {"step_index": 0}, {"owner": "other"},
                                 {"action_name": "other"}, {"action_call_id": None}])
def test_local_selection_cannot_move_to_another_slot(bad):
    slot = _slot()
    slot["payload"]["data"].update(bad)
    with pytest.raises(ConversationConflict, match="binding differs"):
        _check(slot)


@pytest.mark.parametrize("patch", [{"external_state_verified": 0}, {"source": "external"},
                                   {"result": {"external_state_verified": True}}, {"status": "other"}])
def test_even_rehashed_selection_cannot_claim_external_success(patch):
    slot = _slot()
    output: dict[str, JsonValue] = {"status": "verified", "source": "stored_connector_result", "external_state_verified": False,
              "result": {"external_state_verified": False}}
    _finish(slot, output)
    _check(slot)
    _finish(slot, {**output, **patch})
    with pytest.raises(ConversationConflict):
        _check(slot)


def test_sealed_capture_checks_owner_sequence_limit_and_digest():
    def event(kind, data):
        return SimpleNamespace(event_type="CONNECTOR_CAPTURE_" + kind, payload={"data": data})

    binding: dict[str, JsonValue] = {"owner": "original", "operation": "request"}
    source = canonical_sha256(binding)
    raw = "één".encode()
    digest = hashlib.sha256(raw).hexdigest()
    rows = [event("STARTED", binding),
            event("CHUNK", {"index": 0, "bytes": base64.b64encode(raw[:1]).decode()}),
            event("CHUNK", {"index": 1, "bytes": base64.b64encode(raw[1:]).decode()}),
            event("SEALED", {"length": len(raw), "sha256": digest})]
    verify = engine().connector_capture_bytes
    assert verify(rows, "original", source, len(raw)) == (raw, digest)
    for events, owner, bound in ((rows, "other", 100), (rows, "original", len(raw)-1),
                                  (rows[:-1], "original", 100), (rows[:1]+rows[2:], "original", 100)):
        with pytest.raises(ConversationConflict):
            verify(events, owner, source, bound)
    rows[-1].payload["data"]["sha256"] = DIGEST
    with pytest.raises(ConversationConflict, match="hash differs"):
        verify(rows, "original", source, 100)


@pytest.mark.parametrize("bad", [{"offset": False}, {"next_offset": 1}, {"sha256": IDENTIFIER},
                                 {"external_state_verified": 0}, {"contract": "v2"}])
def test_every_page_keeps_character_offset_and_proof(bad):
    page = {"contract": "EvaStoredConnectorPage/v1", "offset": 0, "next_offset": 2, "text": "éñ",
            "sha256": DIGEST, "external_state_verified": False}
    output = {"external_state_verified": False, "result": {"contract": "EvaStoredConnectorPages/v1",
              "pages": [page, dict(page)], "sha256": DIGEST, "external_state_verified": False}}
    assert engine().connector_local_pages(output, DIGEST)
    output["result"]["pages"][1].update(bad)
    assert not engine().connector_local_pages(output, DIGEST)


def test_source_and_reference_require_the_original_receipt_and_exact_digests():
    native = engine()
    assert native.connector_reader_parts(READER, READER_PREFIX) == (IDENTIFIER, DIGEST)
    for invalid in [READER + "a", READER[:-1], READER.replace(DIGEST, DIGEST.upper()), None]:
        assert native.connector_reader_parts(invalid, READER_PREFIX) is None
    observation: dict[str, JsonValue] = {"text": "original"}
    proof: dict[str, JsonValue] = {"evidence": {"observation": dict(observation)}}
    output: dict[str, JsonValue] = {"proof": proof, "result": observation}
    receipt = SimpleNamespace(call=SimpleNamespace(call_id="call"), output=output)
    source = {"thread_id": "thread", "step_index": 0, "call_id": "call", "observation_key": "result",
              "receipt_sha256": canonical_sha256(output), "proof_sha256": canonical_sha256(proof),
              "source_ingress_sha256": IDENTIFIER}
    assert native.connector_source_identity(source)
    assert not native.connector_source_identity(dict(source, step_index=False))
    assert not native.connector_source_identity(dict(source, unrelated=True))
    assert native.connector_source_matches(source, receipt)
    assert not native.connector_source_matches(dict(source, proof_sha256=DIGEST), receipt)
    observation["text"] = "altered"
    assert not native.connector_source_matches(dict(source, receipt_sha256=canonical_sha256(output)), receipt)

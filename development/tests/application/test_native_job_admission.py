"""Admission controls at the boundary between native replay and the queue."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.application.independent_work import admitted, continue_group, group_request, group_slot
from eva.application.work_context import work_context_metadata
from eva.contracts.canonical_json import canonical_sha256


def _group(items):
    turn = SimpleNamespace(audience=SimpleNamespace(kind="private_person"), project_id=None,
                           reply_context=None, observation_binding=None, media_context=None,
                           conversation_id="dashboard:example", text="Doe parallel: " + "; ".join(items))
    first = ConversationActionCall("original", "start_digital_work", {
        "task": group_request(items), "acceptance_message": None, "prior_work_id": None})

    def receipt(call, index, work_id):
        return SimpleNamespace(call=call, output={
            "status": "verified",
            "independent_slot": {"index": index, "count": len(items), "digest": canonical_sha256(list(items))},
            "operation_result": {"work": {"work_id": work_id, "state": "admitted", "stop_requested": False}}})

    return turn, first, receipt


def test_unconfirmed_slot_may_end_a_replay_but_cannot_have_a_successor():
    turn, first, receipt = _group(("Vergelijk isolatie van kurk", "Onderzoek warmtepompen in Italië",
                                   "Controleer de prijzen van wol"))
    def stored(index):
        call = ConversationActionCall("independent_" + canonical_sha256([first.call_id, index])[:32],
                                      first.name, first.arguments)
        return receipt(call, index, f"work:{index}")

    rows = [receipt(first, 0, "work:0"), stored(1), stored(2)]
    rows[1].output["operation_result"] = {"status": "source_unavailable", "work": None}
    actions = SimpleNamespace(continuation_action_names=pytest.fail, execute_step=pytest.fail)
    assert "1 van de 3" in continue_group(turn, rows[:2], actions, lambda: None)
    with pytest.raises(ConversationConflict, match="follows an unconfirmed slot"):
        continue_group(turn, rows, actions, lambda: None)


def test_replay_reuses_exact_slot_and_rejects_duplicate_queue_identity():
    items = ("Vergelijk isolatie van kurk", "Onderzoek warmtepompen in Italië")
    turn, first, receipt = _group(items)
    assert group_slot(turn, first, -1) is None and group_slot(turn, first, len(items)) is None
    receipts = [receipt(first, 0, "work:1")]
    calls = []

    def queue(current, call, *, step_index):
        assert current is turn and step_index == 1
        assert call.call_id == "independent_" + canonical_sha256(["original", 1])[:32]
        calls.append(call.call_id)
        return receipt(call, step_index, "work:2")

    actions = SimpleNamespace(continuation_action_names=lambda _: (first.name,), execute_step=queue)
    for _ in range(2):
        assert "alle 2" in continue_group(turn, receipts, actions, lambda: None)
    assert len(calls) == 1
    receipts[1] = receipt(receipts[1].call, 1, "work:1")
    with pytest.raises(ConversationConflict, match="duplicate independent"):
        continue_group(turn, receipts, actions, lambda: None)


@pytest.mark.parametrize("flag", [0, None, True, "", "false"])
def test_only_literal_false_counts_as_not_stopped(flag):
    work = {"work_id": "work:1", "state": "admitted", "stop_requested": flag}
    assert not admitted(SimpleNamespace(output={"status": "verified", "operation_result": {"work": work}}))


def test_metadata_bounds_and_recency_do_not_leak_result_content():
    now = datetime(2026, 12, 21, tzinfo=UTC)
    rows = [SimpleNamespace(
        spec=SimpleNamespace(work_id=str(i), created_at="2026-10-15T12:00:00Z"),
        title="Follow-up", state="verified", stop_requested_at=None,
        result=SimpleNamespace(completed_at="2026-12-20T12:00:00Z", output="secret"),
        updated_at=now - timedelta(hours=i+24)) for i in range(21)]
    view = work_context_metadata(rows, now)
    assert view["truncated"] and len(view["jobs"]) == 20
    assert view["jobs"][0]["recent_outcome"] and not view["jobs"][1]["recent_outcome"]
    assert "secret" not in str(view)

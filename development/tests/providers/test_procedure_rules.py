"""Native procedure contract boundaries, independent of a live executor."""
import json
from types import SimpleNamespace as Record

import pytest

from eva.application.conversation import ConversationConflict
from eva.application.procedure_references import ProcedureReferenceRejected, ProcedureScope
from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256


def test_continuation_can_only_follow_current_principal_aliases():
    scopes = tuple(ProcedureScope("t", "i", name) for name in ("owner", "alias"))
    calls = []

    def page(*, principal_id, project_id, cursor):
        calls.append((principal_id, project_id, cursor))
        return [], None

    native = engine()
    selected, _, token = native.procedure_page(scopes, "", page)
    assert selected is scopes[0]
    with pytest.raises(ProcedureReferenceRejected, match="scope is unavailable"):
        native.procedure_page(scopes[:1], token, page)
    assert native.procedure_page(scopes, token, page) == (scopes[1], [], None)
    assert calls == [("owner", None, ""), ("alias", None, "")]


def test_uncertain_execution_has_no_automatic_replay():
    native = engine()
    call = Record(call_id="call", name="run_reusable_procedure", arguments={"document_id": "id"})
    identity = {"principal_id": "owner", "execution_namespace": "job"}
    admitted = native.procedure_admission(identity, call, [])
    event = Record(event_type="PROCEDURE_ACTION_ADMITTED", payload={"data": admitted})
    with pytest.raises(ConversationConflict, match="automatic replay disabled"):
        native.procedure_replay(admitted, [event], "procedure_execution_started")
    result: dict[str, JsonValue] = {"status": "execution_completed"}
    saved = Record(payload={"data": {"result": result, "result_sha256": canonical_sha256(result)}})
    assert native.procedure_replay(admitted, [event, saved], "procedure_action_completed") == result
    result["status"] = "changed"
    with pytest.raises(ConversationConflict, match="receipt unavailable"):
        native.procedure_replay(admitted, [event, saved], "procedure_action_completed")


def test_context_is_bounded_even_for_multibyte_descriptions():
    used = set()

    def candidates():
        for i in range(100):
            wire = {"contract": "ProcedureReference/v1", "document_id": str(i), "use_when": "🧭" * 800}
            yield "owner", Record(document_id=str(i), content=json.dumps(wire))

    context, = engine().procedure_listing(candidates(), used, None, None, None)
    header, *lines = context.splitlines()
    assert len(header) < 400 and len(context) <= 4096
    assert used == {"owner"} and lines
    assert all(json.loads(line)["use_when"] == "🧭" * 400 for line in lines)


def test_selecting_disabled_execution_does_not_invoke_a_program():
    call = Record(name="run_reusable_procedure", arguments={})
    with pytest.raises(ConversationConflict, match="action is unknown"):
        engine().procedure_arguments(call, False)

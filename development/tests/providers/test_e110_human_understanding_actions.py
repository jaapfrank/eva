"""The existing learning tool exposes an own-behavior adjustment, not new rights."""
import pytest
from eva.providers.human_understanding_actions import HumanUnderstandingActions
from tests.application.test_housemate_development import source


def test_existing_tool_exposes_personality_delta_without_adding_another_action():
    tools = HumanUnderstandingActions.conversation_tools()
    assert len(tools) == 1 and tools[0].name == "record_human_understanding"
    assert "personality_delta" in tools[0].input_schema["properties"]["kind"]["enum"]
    # Existing argument envelope and source/revision validation remain in use.
    assert "previous_source_ref" in tools[0].input_schema["required"]
    assert not tools[0].input_schema["additionalProperties"]


def test_delta_cannot_turn_into_unbounded_profile_text():
    with pytest.raises(ValueError,match="compact"):
        source("x"*401)
    assert source("x"*400)["learning_context"]["records"][0]["record"]["kind"] == "personality_delta"


@pytest.mark.parametrize("version", [1, 2])
def test_learning_wire_and_evidence_are_identical_on_replay_and_reread(version):
    import hashlib
    import json
    from eva.application.conversation import ConversationTurn
    from eva.application.human_understanding import (
        build_document_and_record, parse_human_understanding_record,
    )

    turn = ConversationTurn.private("tenant", "installation", "owner", "conversation",
                                    "source", "Een korte reactie graag.", "2026-10-24T09:00:00Z")
    arguments = dict(kind="person_hypothesis", interpretation="Eén zin, graag.",
                     uncertainty_reason="Voorlopig", review_at=None, outcome="open",
                     previous_source_ref=None, previous_evidence_ref=None)
    doc, record = build_document_and_record(turn, arguments, replay_version=version)
    expected = dict(arguments, version=version, recorded_at=turn.occurred_at,
                    source_text_sha256=hashlib.sha256(turn.text.encode()).hexdigest())

    def wire(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()

    encoded = wire(expected)
    evidence = "human-understanding:" + hashlib.sha256(encoded).hexdigest()
    assert doc.content.encode() == b"Eva human understanding v1\n" + encoded
    assert doc.evidence_ref == evidence
    identity = [turn.tenant_id, turn.installation_id, turn.principal_id,
                turn.conversation_id, turn.message_id, evidence]
    assert doc.document_id == "human-understanding:" + hashlib.sha256(wire(identity)).hexdigest()
    assert record == expected == parse_human_understanding_record(doc.content, evidence_ref=evidence)
    for altered in (doc.content + " ", doc.content.replace("Eén", "Een"),
                    doc.content.replace('{"', '{"kind":"person_hypothesis","', 1)):
        with pytest.raises(ValueError):
            parse_human_understanding_record(altered, evidence_ref=evidence)
    with pytest.raises(ValueError):
        parse_human_understanding_record(doc.content, evidence_ref="human-understanding:" + "0" * 64)


def test_dashboard_cannot_substitute_a_projection_for_a_retained_learning_record():
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from eva.application.conversation import ConversationTurn
    from eva.application.human_understanding import build_document_and_record
    from eva.bootstrap.dashboard_memory import memory_view

    turn = ConversationTurn.private("tenant", "installation", "owner", "conversation",
                                    "source", "Korte reacties.", "2026-10-24T09:00:00Z")
    doc, record = build_document_and_record(turn, dict(
        kind="person_hypothesis", interpretation="Korte reacties.", uncertainty_reason="Voorlopig",
        review_at=None, outcome="open", previous_source_ref=None, previous_evidence_ref=None))
    head = {"source_ref": doc.source_ref, "evidence_ref": doc.evidence_ref, "record": record}
    fact = SimpleNamespace(subject=doc.principal_id, predicate="memory.observation", fact_id="answer",
                           source_ref=doc.source_ref, evidence_ref=doc.evidence_ref,
                           value={"text": "Voorlopig", "learning_context": {"records": [head]}})
    reader = SimpleNamespace(_owner=turn.principal_id, _tenant=turn.tenant_id,
                             _installation=turn.installation_id, _binding="binding",
                             page=lambda **kwargs: (), owner_identity=lambda **kwargs: {},
                             document_reference=lambda *args, **kwargs: ("one", doc, "retained"))
    runtime = SimpleNamespace(_owner_memory_sources=lambda: reader,
                              _memory=SimpleNamespace(recall_for_presence=lambda query:
                                                      SimpleNamespace(confirmed_facts=(fact,))))
    now = datetime(2026, 10, 24, 10, tzinfo=UTC)
    assert memory_view(runtime, now=now)["memories"][0]["text"] == record["interpretation"]
    head["record"] = dict(record, interpretation="Gewijzigd.")
    assert memory_view(runtime, now=now)["memories"] == []

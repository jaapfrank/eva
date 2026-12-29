"""One-off adjustments, repeated preferences, current authority and revocation."""
from dataclasses import replace
from datetime import datetime, timedelta, UTC
from unittest.mock import Mock

import pytest

from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.projection.hindsight import HindsightMemoryEngine, HindsightProjectionConfig
from eva.application.conversation import (
    ConversationActionCall as Call, ConversationActionInputRejected, LivingConversation,
)
from eva.application.memory import RecallCurrentFacts
from eva.application.preference_feedback import (
    PreferenceExchange, PrivateSources, current_cue, feedback_history, preference_hint,
)
from eva.providers.human_understanding_actions import ACTION, HumanUnderstandingActions
from tests.application.test_contact_model import IDENTITY, Model, turn
from tests.application.test_revisit_signal import pair

NOW = datetime(2026, 12, 15, 11, tzinfo=UTC)
STAMP = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
GOAL = "Vat het verslag samen"


def query(goal=GOAL, principal="one"):
    t = turn("next", goal, principal)
    return RecallCurrentFacts(recall_id="conversation:next", tenant_id=t.tenant_id, installation_id=t.installation_id,
        principal_id=principal, audience=t.audience, conversation_id="voice:new-session", project_id=None,
        query_purpose="conversation_reply", requested_valid_at=STAMP, scope={"kind": "person", "principal_id": principal},
        subject_ids=(principal,), query_text=goal)


def history(change="Dat is me te lang.", goal=GOAL, accepted="Zo is het goed.", principal="one"):
    observations = []
    for session in (2, 1):
        for i, text in enumerate((goal, change, accepted)):
            at = NOW - timedelta(hours=session, minutes=3 - i)
            observations.append(PreferenceExchange(f"id-{session}-{i}", f"voice:session-{session}",
                text, "Eerdere reactie.", at, at + timedelta(seconds=2), principal))
    return tuple(observations)


def hint(rows, goal=GOAL):
    return preference_hint(query(goal), rows, ("one",))


@pytest.mark.parametrize(("goal", "correction", "word"), [
    (GOAL, "Dat is me te lang.", "te lang"),
    ("Speel de muziek in de werkkamer", "Het mag wel wat zachter.", "zachter"),
])
def test_one_off_accepted_and_later_withdrawn(goal, correction, word):
    rows = history(correction, goal)
    feedback = feedback_history(rows)
    assert len(feedback) == 2 and feedback[0].outcome == "accepted"
    assert feedback[0].evidence == tuple(item.message_id for item in rows[:3])
    assert word in feedback[0].adjustment.direction
    assert feedback_history(rows[:2])[0].outcome == "unknown"
    assert not hint(rows[:3], goal)
    assert word in hint(rows, "Kun je " + goal + " alsjeblieft?")
    assert hint(rows, "Sla de muziek in de werkkamer over") is None
    assert hint(rows, goal + " in een ander project") is None
    assert hint(rows, "Vanavond " + goal) is None
    assert hint(rows + (replace(rows[-1], text="Vergeet die voorkeur.", at=NOW-timedelta(seconds=5)),), goal) is None
    assert not hint(history("Vanavond liever wat zachter.", goal), goal)
    assert not hint(history("Dit keer liever iets korter.", goal), goal)


@pytest.mark.parametrize("reply", ["Ja", "Oké?", "Nee, zo niet.", "Ander onderwerp.", "Dat is beter, maar te fel."])
def test_acceptance_must_be_unambiguous(reply):
    rows = history(accepted=reply)
    assert all(item.outcome != "accepted" for item in feedback_history(rows))
    assert not hint(rows)


def test_no_cross_person_channel_goal_or_authority():
    rows = history()
    for target in (query(principal="two"), replace(query(), project_id="other"),
                   replace(query(), conversation_id="household:guest:example"),
                   replace(query(), query_purpose="initiative"),
                   replace(query(), scope={"kind":"person", "observation_binding_sha256":"a"*64})):
        assert preference_hint(target, rows, (target.principal_id,)) is None
    for changes in ({"principal_id":"different"}, {"channel":"dashboard:else"}, {"text":None},
                    {"at":NOW}, {"at":NOW-timedelta(days=15)}):
        assert not hint((*rows[:-1], replace(rows[-1], **changes)))
    assert not hint((*rows[:-2], replace(rows[-2], reply="Heb ik toestemming?"), rows[-1]))
    assert not hint(rows[:3] + rows[:3])


def test_live_hint_is_separate_from_permission_and_silent_when_ungrounded():
    t = turn(text="Vanavond liever wat zachter.")
    assert current_cue(t, ()) == ()
    assert "Alleen voor het genoemde moment" in current_cue(t, pair(t))[0]
    assert not current_cue(replace(t, project_id="other"), pair(t))
    assert not current_cue(replace(t, text="Laat maar"), pair(t))


def test_hindsight_contact_cache_and_model_context_follow_erasure_and_replacement():
    rows = list(history())
    memory = HindsightMemoryEngine(HindsightProjectionConfig("http://127.0.0.1:1"),
        private_source_resolver=lambda q, refs: PrivateSources((), tuple(rows)))
    app = object.__new__(PydanticConversationModel)
    t = replace(turn("later", GOAL, "one"), occurred_at=STAMP, conversation_id="voice:new-session")
    contact = Model(lambda *_: "Kort.")
    flow = LivingConversation(memory, contact, IDENTITY, contact_model=contact)
    flow.respond(t)
    first = contact.calls[-1][0][2]
    assert first.preference_hint and first.confirmed_facts == ()
    assert "geen toestemming" in first.preference_hint
    assert "te lang" in app._instructions(IDENTITY, first, (), private_dialogue=True, social_contact=True)
    assert "te lang" in app._instructions(IDENTITY, first, (), private_dialogue=True)
    assert "te lang" not in app._instructions(IDENTITY, memory.read_contact_context(query("Toon mijn agenda")), ())
    # The same cached projection must never continue distributing the old hint.
    rows[-1] = replace(rows[-1], text=None)
    assert memory._with_private_sources(query(), first).preference_hint is None
    rows[:] = history("Het mag wel wat korter.")
    current = memory._with_private_sources(query(), first)
    assert current.preference_hint and "korter" in current.preference_hint and "te lang" not in current.preference_hint
    rows.clear()
    assert memory._with_private_sources(query(), first).preference_hint is None


def test_storage_guard_for_unqualified_temporary_profile():
    tool = HumanUnderstandingActions(None, source_reader=Mock(), submit=Mock())
    request = replace(turn(text="Vanavond liever wat zachter."), occurred_at=STAMP)
    call = Call("one", ACTION, {"kind":"personality_delta", "interpretation":"Altijd zachter.",
        "uncertainty_reason":"Voorlopig.", "review_at":None, "outcome":"open",
        "previous_source_ref":None, "previous_evidence_ref":None})
    with pytest.raises(ConversationActionInputRejected):
        tool._validate(request, call, None, None, NOW)
    tool.submit.assert_not_called()


@pytest.mark.parametrize("reply", ["Ik wil dat niet meer", "Maak het niet meer zo kort",
    "Die voorkeur mag weg", "Nee, zo niet.", "Nee, toch liever een uitgebreide versie."])
def test_negative_reaction_to_later_use_resets_hint(reply):
    rows = history()
    later = (replace(rows[0], message_id="use", at=NOW-timedelta(seconds=35),
                     replied_at=NOW-timedelta(seconds=33)),
             replace(rows[1], message_id="response", text=reply, at=NOW-timedelta(seconds=18),
                     replied_at=NOW-timedelta(seconds=16)))
    assert hint(rows) and not hint(rows + later)


def test_dont_normalize_away_ownership_or_units_or_accept_an_answer_to_a_question():
    from eva.application.preference_feedback import adjustment, withdrawn
    assert not withdrawn("Vergeet de boodschappen niet.")
    assert not adjustment("Liever water.")
    assert not hint(history(goal="Reken -50% uit"), "Reken +50% uit")
    assert not hint(history(goal="Vat mijn verslag samen"), "Vat dit verslag samen")
    assert not hint(history(goal="Vat mijn verslag samen"), "Vat ons verslag samen")
    rows = history()
    assert not hint((*rows[:-2], replace(rows[-2], reply="Tekst. " * 120 + "Akkoord?"), rows[-1]))


@pytest.mark.parametrize(("temporary", "kind"), [
    ("Vanavond heb ik zin in thee", "person_hypothesis"),
    ("Vanavond liever wat zachter.", "personality_delta"),
])
def test_local_legacy_head_cannot_return_through_predecessor_or_compaction(temporary, kind):
    from eva.application.human_understanding import (
        build_human_understanding_document, parse_human_understanding_record, current_person_context,
    )
    from eva.application.housemate_development import _deltas
    from tests.application.test_current_person_context import source, engine, query as original_query
    prior = source("before", "2026-10-20T10:00:00Z", kind=kind)
    t = replace(turn("later", temporary), occurred_at="2026-10-20T10:01:00Z")
    arguments = dict(kind=kind, interpretation="Altijd zo.", uncertainty_reason="Onzeker.",
        outcome="open", review_at=None, previous_source_ref=prior["source_ref"],
        previous_evidence_ref=prior["evidence_ref"])
    with pytest.raises(ValueError):
        build_human_understanding_document(t, arguments)
    doc = build_human_understanding_document(t, arguments, replay_version=1)
    record = parse_human_understanding_record(doc.content, evidence_ref=doc.evidence_ref)
    head = dict(record=record, source_ref=doc.source_ref, evidence_ref=doc.evidence_ref)
    context = prior["learning_context"]
    context["records"].insert(0, head)
    current = dict(prior, source_ref=doc.source_ref, evidence_ref=doc.evidence_ref, text=t.text, occurred_at=t.occurred_at)
    for entry in (current, dict(current, text=None, raw_state="compacted",
            content_sha256=record["source_text_sha256"], compacted_at=STAMP)):
        sources = (prior, entry)
        assert not current_person_context(engine(sources).read_contact_context(original_query()))["entries"]
        assert not _deltas(sources, (t.principal_id,), STAMP)


@pytest.mark.parametrize(("case", "expected"), [("repeated", "zachter"), ("revoked", "normaal"),
                                                ("one-off", "normaal"), ("other", "normaal")])
def test_only_authorized_action_can_use_repeated_goal_hint(case, expected, monkeypatch):
    from tests.application.test_contact_model import Actions
    goal = "Controleer het muziekvolume in de leeshoek"
    rows = history("Het mag wat zachter.", goal)
    if case == "one-off":
        rows = history("Vanavond liever wat zachter.", goal)
    elif case == "revoked":
        rows += (replace(rows[-1], text="Vergeet die voorkeur.", at=NOW-timedelta(seconds=10)),)
    elif case == "other":
        goal = "Controleer het muziekvolume in de keuken"
    memory = HindsightMemoryEngine(HindsightProjectionConfig("http://127.0.0.1:1"),
        private_source_resolver=lambda q, refs: PrivateSources((), rows))
    monkeypatch.setattr(memory, "recall_for_presence_fast", memory.read_contact_context)
    class Inspection(Actions):
        def memory_query_hints(self, turn):
            return ()

    actions = Inspection()
    monkeypatch.setattr(actions, "action_names", ("inspect_item",))
    calls = []

    class Decision(Model):
        def generate(self, *args, **kwargs):
            hint = args[2].preference_hint or ""
            calls.append(tuple(kwargs["available_actions"]))
            self.choose = lambda *_: Call("call", "inspect_item",
                {"target": "zachter" if "zachter" in hint else "normaal"})
            return super().generate(*args, **kwargs)

    contact = Decision(None)
    work = Model(lambda *_: "Gecontroleerd.")
    t = replace(turn("later", goal, "one"), occurred_at=STAMP, conversation_id="voice:new-session")
    LivingConversation(memory, work, IDENTITY, actions, contact_model=contact).respond(t)
    assert len(work.calls) == len(calls) == 1
    assert "inspect_item" in calls[0]
    assert set(calls[0]) <= {"inspect_item", "search_personal_memory"}
    receipt = work.calls[0][1]["completed_action"]
    assert receipt.output["status"] == "verified" and receipt.call.arguments["target"] == expected


def test_fast_path_cannot_skip_a_confirmed_preference():
    from eva.application.preference_feedback import possible_reuse
    rows = history()
    for current in (GOAL, f"Kun je {GOAL} alsjeblieft?", GOAL + "\nSemantische zoekconcepten: verslag"):
        assert hint(rows, current)
        assert possible_reuse((row.text for row in rows), current)
    assert not possible_reuse((row.text for row in rows), "Ander doel")
    assert not possible_reuse((row.text for row in rows[:3]), GOAL)
    assert not possible_reuse((row.text for row in history("Nu liever wat korter.")), GOAL)


def test_time_scope_is_not_just_the_word_now():
    from eva.application.preference_feedback import local_only
    assert not local_only("Je doet dat nu al vaak, geef eens een korter antwoord.")
    assert not local_only("Ik wil vanaf nu altijd bondige samenvattingen.")
    assert local_only("Alleen voor nu graag de korte versie.")
    assert local_only("Ik heb nu zin in thee.")
    assert local_only("Vanavond even anders dan altijd.")


@pytest.mark.parametrize("text", ["Alleen dit antwoord graag wat korter.",
                                 "Voor dit gesprek mag het wat rustiger.",
                                 "Gebruik uitsluitend deze keer een formele toon."])
def test_scoped_style_choice_cannot_become_a_permanent_personality_delta(text):
    from eva.application.human_understanding import build_human_understanding_document
    choice = dict(kind="personality_delta", interpretation="Voortaan zakelijk.",
                  uncertainty_reason="Alleen dit gesprek.", review_at=None, outcome="open",
                  previous_source_ref=None, previous_evidence_ref=None)
    with pytest.raises(ValueError, match="one-off adjustment"):
        build_human_understanding_document(turn(text=text), choice)
    assert build_human_understanding_document(turn(text="Vanaf nu graag altijd korter."), choice)

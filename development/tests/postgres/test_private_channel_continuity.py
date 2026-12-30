"""Only synthetic retained exchanges in the disposable PostgreSQL fixture."""

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from tests.postgres.test_people_memory_overview import (
    NOW,
    people_memory_engine,  # noqa: F401
    selected_private_case,  # noqa: F401
)
from tests.postgres.test_recent_private_exchanges import seed

from eva.application.conversation import ConversationTurn, RecentConversationMessage
from eva.bootstrap import private_continuity as continuity


def _time(seconds):
    return (NOW - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def session(selected_private_case, monkeypatch):  # noqa: F811
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(continuity, "datetime", Clock)
    case = selected_private_case
    turn = ConversationTurn.private(case.query.tenant_id, case.query.installation_id,
                                    str(case.owner), f"dashboard:{case.binding}", "next", "En die?", _time(0))
    replies = {}
    runtime = SimpleNamespace(
        private_person_memory_sources=lambda principal: case.reader,
        _journal=lambda _: SimpleNamespace(committed_reply=lambda source: replies.get(source.message_id)),
    )
    return case, runtime, turn, replies


def test_switch_twice_then_reply_locally_and_erase(session):
    case, runtime, turn, replies = session
    first = seed(case, "original", seconds=50, principal="telegram:101", conversation="telegram:101",
                 content="Het gaat over aquarel.")
    replies[first.source_ref] = SimpleNamespace(generated_at=_time(48), text="De koele tinten?")
    voice = replace(turn, conversation_id="voice:private")
    previous, = continuity.with_private_continuity(runtime, voice, ())
    assert "aquarel" in previous.text and "koele tinten" in previous.text
    seed(case, "voice", seconds=35, conversation=voice.conversation_id, content="Met extra blauw.")
    local = RecentConversationMessage("Eva", "En de lucht?", _time(5))
    result = continuity.with_private_continuity(runtime, turn, (local,))
    assert [item.occurred_at for item in result] == [_time(50), _time(35), _time(5)]
    assert "aquarel" in result[0].text and "extra blauw" in result[1].text
    assert "geen nieuwe opdracht" in result[0].text and "niet bewezen gelezen" in result[0].text
    assert continuity.with_private_continuity(runtime, turn, result) == result
    case.outbox.erase_content(principal_sha256=hashlib.sha256(first.principal_id.encode()).hexdigest(),
                              document_id=first.document_id, operation_sha256="ac" * 32, erased_at=NOW)
    rechecked = continuity.with_private_continuity(runtime, turn, result)
    assert rechecked == result[1:]


def test_bounded_context_excludes_private_history_with_invalid_scope_or_source(session):
    case, runtime, turn, _replies = session
    seed(case, "too-old", seconds=86401, conversation="voice:old")
    seed(case, "latest", seconds=20, conversation="voice:allowed", content="q" * 2400)
    seed(case, "earlier", seconds=35, conversation="voice:allowed", content="x" * 2400)
    seed(case, "erased-ingress", seconds=10, conversation="voice:other",
         ingress_changes={"content_erasure": {"status": "erased"}, "text": None})
    seed(case, "same", seconds=8, conversation=turn.conversation_id)
    seed(case, "other-person", seconds=7, conversation="voice:stranger", principal="other")
    seed(case, "private-project", seconds=6, conversation="voice:project", project="project:other")
    result = continuity.with_private_continuity(runtime, turn, ())
    assert len(result) == 2 and "xxx" in result[0].text and "qqq" in result[1].text
    assert sum(len(item.text.split("geen nieuwe opdracht: ")[1]) for item in result) <= 1800
    assert continuity.with_private_continuity(runtime, replace(turn, project_id="bound"), result) == ()
    assert continuity.with_private_continuity(runtime, replace(turn, conversation_id="unknown"), result) == ()
    local = tuple(RecentConversationMessage("user", f"local {i}", _time(12 - i)) for i in range(12))
    assert continuity.with_private_continuity(runtime, turn, local) == local


def test_delayed_turn_limits_to_exchanges_at_or_before_its_own_time(session):
    case, runtime, turn, replies = session
    delayed = replace(turn, occurred_at=_time(30))
    seed(case, "older", seconds=45, conversation="voice:private", content="Eerst aquarel.")
    same = seed(case, "same-second", seconds=30, conversation="voice:private", content="Dan pastel.")
    replies[same.source_ref] = SimpleNamespace(generated_at=_time(29), text="Pas later geantwoord.")
    for seconds in (20, 10):
        seed(case, f"future-{seconds}", seconds=seconds, conversation="voice:private")
    result = continuity.with_private_continuity(runtime, delayed, ())
    assert [item.occurred_at for item in result] == [_time(45), _time(30)]
    assert "Dan pastel." in result[1].text and "Pas later" not in result[1].text


@pytest.mark.parametrize("from_telegram", [True, False])
def test_two_hints_then_two_implicit_references_cross_the_same_owner_bridge(session, monkeypatch, from_telegram):
    from unittest.mock import Mock
    from eva.application.conversation import LivingConversation
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
    from tests.application.test_contact_model import IDENTITY, Model
    from tests.application.test_conversation import _Memory
    from tests.postgres.test_people_memory_overview import _document

    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    case, _, dashboard, _ = session
    telegram = ConversationTurn.private(dashboard.tenant_id, dashboard.installation_id,
        "telegram:101", "telegram:101", "telegram:101:1", "Test", _time(0))
    origin, destination = (telegram, dashboard) if from_telegram else (dashboard, telegram)
    hints = ("De blauwe map heet Nachttrein.", "De groene map heet Zeebries.")
    questions = ("Hoe heet de eerste ook alweer?", "En de tweede?")
    answers = ("Die heet Nachttrein.", "Die heet Zeebries.")

    def choose(turn, context):
        if turn.text in hints:
            return ("Blauw genoteerd.", "Groen genoteerd.")[hints.index(turn.text)]
        # Derive the answer only from the actual context passed to the model.
        messages = model.calls[-1][0][3]
        paired = [item for item in messages if item.role == "Eerder privégesprek"]
        selected = paired[questions.index(turn.text)]
        title = selected.text.split(" map heet ", 1)[1].split(".", 1)[0]
        return f"Die heet {title}."

    model = Model(choose)
    memory = _Memory()
    runtime = PostgresHindsightMemoryRuntime(case.engine, Mock(),
        LivingConversation(memory, model, IDENTITY), Mock(), Mock(),
        runtime_tenant_id=dashboard.tenant_id, runtime_installation_id=dashboard.installation_id,
        background_work_enabled=False)
    monkeypatch.setattr(runtime, "private_person_memory_sources", lambda principal: case.reader)
    # Older retained context may be requested explicitly but must not expand the two-source window.
    seed(case, "older", seconds=90, principal=origin.principal_id, conversation=origin.conversation_id,
         content="De gele map heet Zomerzon.", ingress_changes={"text": "De gele map heet Zomerzon."})
    docs = []
    for i, hint in enumerate(hints):
        source = replace(origin, message_id=f"{origin.conversation_id}:hint:{i}",
                         occurred_at=_time(60 - i * 10), text=hint)
        runtime._respond_admitted(source)
        doc = replace(_document(f"hint-{i}"), tenant_id=source.tenant_id, installation_id=source.installation_id,
            principal_id=source.principal_id, audience=source.audience, conversation_id=source.conversation_id,
            source_ref=source.message_id, evidence_ref="conversation-reply:" + source.message_id,
            document_id=f"{source.conversation_id}:exchange:{source.message_id}",
            occurred_at=source.occurred_at, retention_mode="dream", content=source.text)
        case.outbox.enqueue(doc)
        docs.append(doc)

    # Both reply threads must be checked together on each turn, even when
    # their source and target principals differ across the private bridge.
    from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
    grouped = PostgresOperationalTimeline.interest_events
    batches = []

    def observe_batch(self, keys):
        batches.append(tuple(key.thread_id for key in keys))
        return grouped(self, keys)

    monkeypatch.setattr(PostgresOperationalTimeline, "interest_events", observe_batch)
    expected_threads = tuple("conversation:" + doc.source_ref for doc in docs)
    for i, question in enumerate(questions):
        turn = replace(destination, message_id=f"{destination.conversation_id}:question:{i}",
                       occurred_at=_time(20 - i * 10), text=question)
        reply = runtime._respond_admitted(turn)
        recent = model.calls[-1][0][3]
        assert [m.occurred_at for m in recent] == [_time(60), _time(50)] + [_time(20)] * (2 * i)
        assert [m.role for m in recent[:2]] == ["Eerder privégesprek"] * 2
        assert hints[0] in recent[0].text and "Blauw genoteerd." in recent[0].text
        assert hints[1] in recent[1].text and "Groen genoteerd." in recent[1].text
        assert all("Zomerzon" not in m.text for m in recent)
        if i:
            assert [m.text for m in recent[2:]] == [questions[0], answers[0]]
        assert reply.text == answers[i]
        assert runtime._respond_admitted(turn) == reply and len(model.calls) == 3 + i
        assert batches.count(expected_threads) == i + 1

    for principal, channel in (("telegram:202", "telegram:202"),
                               ("guest-room-visitor", "household:guest:screen"),
                               ("other", dashboard.conversation_id)):
        other = ConversationTurn.private(turn.tenant_id, turn.installation_id,
            principal, channel, "new", "En die?", _time(0))
        assert continuity.with_private_continuity(runtime, other, recent[:2]) == ()
        assert continuity.search_private_history(runtime, other, "Zomerzon") == ()
    with monkeypatch.context() as revoked:
        revoked.setattr(case.reader, "_bindings", None)
        assert continuity.with_private_continuity(runtime, turn, recent[:2]) == ()
        assert continuity.search_private_history(runtime, turn, "Zomerzon") == ()

    matches = continuity.search_private_history(runtime, turn, "Zomerzon")
    assert len(matches) == 1 and "gele map" in matches[0].text
    case.outbox.erase_content(principal_sha256=hashlib.sha256(origin.principal_id.encode()).hexdigest(),
        document_id=docs[0].document_id, operation_sha256="b4" * 32, erased_at=NOW)
    rechecked = continuity.with_private_continuity(runtime, turn, recent)
    assert all(hints[0] not in m.text for m in rechecked)
    assert any(hints[1] in m.text for m in rechecked)
    assert continuity.search_private_history(runtime, turn, "blauwe map") == ()


@pytest.mark.parametrize("to_telegram", [True, False])
def test_ambiguous_channel_switch_at_model_boundary(session, tmp_path, monkeypatch, to_telegram):
    from tests.model.test_pydantic_conversation_model import _identity, _memory, _phase_transport_adapter
    from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience

    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    case, runtime, dashboard, _ = session
    telegram = ConversationTurn.private(dashboard.tenant_id, dashboard.installation_id,
        "telegram:101", "telegram:101", "telegram:101:2", dashboard.text, _time(0))
    origin, target = (dashboard, telegram) if to_telegram else (telegram, dashboard)
    titles = ("Koperwiek", "Stormmeeuw")
    docs = []
    for seconds, title in zip((50, 30), titles):
        content = f"Ik heb een map voor {title}."
        docs.append(seed(case, title, seconds=seconds, conversation=origin.conversation_id,
                         principal=origin.principal_id, content=content, ingress_changes={"text": content}))

    def prompt(turn, recent, *, excluded=()):
        import json
        model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Test.",))])
        memory = _memory()
        recall = memory.recall.model_copy(update={"tenant_id": turn.tenant_id,
            "principal_id": turn.principal_id, "conversation_id": turn.conversation_id})
        model.generate(turn, _identity(), replace(memory, recall=recall), recent)
        serialized = json.dumps(requests, ensure_ascii=False)
        assert not any(title in serialized for title in excluded)
        return requests[0]["instructions"]

    both = continuity.with_private_continuity(runtime, target, ())
    assert len(both) == 2
    instructions = prompt(target, both)
    assert all(title in instructions for title in titles)
    assert "Vraag dan kort naar één onderscheidend kenmerk" in instructions
    assert "vorige lokale uitwisseling is beurt" not in instructions

    from tests.postgres.test_delegated_work_store import _id, _seed_authority
    from eva.application.telegram_ingress import TelegramPrincipalBinding, TelegramPrincipalBindings
    from eva.adapters.postgres.people_memory_overview import PostgresOwnerMemorySources

    label = f"second-person-{to_telegram}"
    scope, _, binding = _seed_authority(case.engine, label)
    owner = _id(label, "principal")
    mappings = TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, str(case.owner), ("101",), str(case.binding)),
        TelegramPrincipalBinding(202, str(owner), ("202",), str(binding)),
    ))
    second = PostgresOwnerMemorySources(case.engine, tenant_id=target.tenant_id,
        installation_id=target.installation_id, owner=owner, binding=binding,
        authority_scope=scope, telegram_bindings=mappings)
    runtime.private_person_memory_sources = lambda pid: second if pid == "telegram:202" else case.reader
    assert mappings.private_bridge_principal(principal_id=str(owner), principal_binding_id=binding) == "telegram:202"
    seed(case, "second", conversation=f"dashboard:{binding}", principal=str(owner),
         content="Eigen map Vink.", ingress_changes={"text": "Eigen map Vink."})
    shared = "household:home:conversation:screen"
    person = dashboard.principal_id
    screen = replace(dashboard, conversation_id=shared, message_id=shared + ":2",
        audience=MemoryAudience.household(principal_id=person, household_id="home",
            consent_ref=HouseholdConsentReference(person, "home", "household-consent:screen")))
    for other in (screen, ConversationTurn.private(target.tenant_id, target.installation_id,
                  "telegram:202", "telegram:202", "telegram:202:2", target.text, _time(0)),
                  ConversationTurn.private(target.tenant_id, target.installation_id,
                  "guest-room-visitor", "household:guest:screen", "guest:2", target.text, _time(0))):
        recent = continuity.with_private_continuity(runtime, other, both)
        if other.principal_id == "telegram:202":
            assert len(recent) == 1 and "Eigen map Vink" in recent[0].text
        else:
            assert not recent
        restricted = prompt(other, recent, excluded=titles)
        assert not any(title in restricted for title in titles)
        assert ("Eigen map Vink" in restricted) == (other.principal_id == "telegram:202")
        assert not continuity.search_private_history(runtime, other, titles[0])

    case.outbox.erase_content(principal_sha256=hashlib.sha256(origin.principal_id.encode()).hexdigest(),
        document_id=docs[0].document_id, operation_sha256="bc" * 32, erased_at=NOW)
    after = prompt(target, continuity.with_private_continuity(runtime, target, both), excluded=titles[:1])
    assert titles[0] not in after and titles[1] in after
    assert "Vraag dan kort naar één onderscheidend kenmerk" in after


def test_full_local_history_bounds_external_query_preserving_ties(session, monkeypatch):
    case, runtime, turn, _ = session
    seed(case, "older", seconds=18, conversation="voice:private")
    seed(case, "tied", seconds=12, conversation="voice:private", content="Tie at oldest")
    seed(case, "newer", seconds=11, conversation="voice:private", content="Still relevant")
    local = tuple(RecentConversationMessage("user", f"local {i}", _time(12 - i)) for i in range(12))
    read = case.reader.recent_channel_exchanges
    calls = []

    def observe(turn, **kwargs):
        result = read(turn, **kwargs)
        calls.append((kwargs.get("after"), len(result)))
        return result

    monkeypatch.setattr(case.reader, "recent_channel_exchanges", observe)
    result = continuity.with_private_continuity(runtime, turn, local)
    assert calls == [(NOW - timedelta(seconds=12), 1)]
    assert "Still relevant" in result[0].text
    assert result[1:] == local[1:]
    # A shorter history still accepts older exchanges, including a tie.
    result = continuity.with_private_continuity(runtime, turn, local[2:])
    assert calls[-1] == (None, 2)
    assert "Tie at oldest" in result[0].text and "Still relevant" in result[1].text
    same = tuple(replace(item, occurred_at=turn.occurred_at) for item in local)
    assert continuity.with_private_continuity(runtime, turn, same) == same
    assert len(calls) == 2

"""A second request must not hijack the result or a targeted stop."""
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
from pathlib import Path

import pytest

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.application.telegram_ingress import TelegramCoreReply, TelegramInboundMessage
from eva.application.conversation import (
    ConversationReplyContext, ConversationStopped, ConversationTurn, GroundedReply, LivingConversation,
)
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.bootstrap.delegated_work_commands import DelegatedWorkConversationCommands
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
from eva.contracts.delegated_work import DelegatedWorkResult
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.postgres.test_scheduled_failure_return import database as delegated_engine
from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_delegated_work_store import _id, _release, _seed_authority, _usage


def _private_work_fixture(delegated_engine, label):
    scope, _, binding = _seed_authority(delegated_engine, label)
    owner = _id(label, "principal")
    store = PostgresDelegatedWorkStore(delegated_engine, scope)
    journal = PostgresConversationJournal(delegated_engine, scope)
    source = "bootstrap/delegated_digital_runner.py"
    root = Path(__file__).resolve().parents[3] / "src/eva"
    profile = DelegatedDigitalProfile("model:controlled", "a" * 64, "b" * 64,
        ("discover_connector_tools", "use_connector_tool"),
        ((source, hashlib.sha256((root / source).read_bytes()).hexdigest()),))
    clock = [NOW]
    service = DelegatedWorkOwnerService(store, owner_principal_id=owner,
        principal_binding_id=binding, clock=lambda: clock[0], digital_profile=profile)
    runtime = object.__new__(PostgresHindsightMemoryRuntime)
    runtime._runtime_tenant_id = "tenant:" + label
    runtime._runtime_installation_id = "installation:" + label
    runtime._journal = lambda turn: journal
    runtime._delegated_work_owner_service = service
    runtime._conversation = LivingConversation(_Memory(), Model(lambda *a: "Vier."), IDENTITY)

    def message(number, text, quote=None):
        clock[0] = NOW + timedelta(seconds=number)
        return ConversationTurn.private("tenant:" + label, "installation:" + label,
            str(owner), "telegram:101", f"telegram:101:{number}", text,
            clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
            reply_context=(None if quote is None else ConversationReplyContext(
                quote.message_id, quote.text, quote.occurred_at)))

    def start_digital(turn):
        journal.admit(turn)
        journal.commit_reply(turn, GroundedReply(turn.conversation_id, turn.message_id,
            "Ik ga ermee aan de slag.", (), turn.occurred_at, "controlled-contact"))
        return service.execute("digital", turn, task=turn.text, request_key=turn.message_id)["work"]["work_id"]

    return runtime, service, journal, clock, message, start_digital


def test_private_tasks_keep_their_own_result_and_stop_target(delegated_engine):
    runtime, service, journal, clock, message, start_digital = _private_work_fixture(
        delegated_engine, "private-interleaving")
    store, binding = service.store, service.principal_binding_id
    commands = DelegatedWorkConversationCommands(service=service)

    def resolve(turn, *, principal_binding_id):
        plan = commands.prepare(turn, principal_binding_id=principal_binding_id)
        return plan() if plan else None

    def command(turn):
        answer = commands.handle(turn, principal_binding_id=binding)
        assert answer is not None
        return answer.text

    def delivered(source, acknowledgement, update_id):
        telegram = PostgresTelegramIngressStore(delegated_engine, tenant_id=source.tenant_id,
            installation_id=source.installation_id)
        chat = source.conversation_id.split(":")[-1]
        number = int(source.message_id.split(":")[-1])
        incoming = TelegramInboundMessage(update_id, chat, number, int(chat), NOW + timedelta(seconds=number),
                                          source.text)
        job = telegram.admit(incoming, principal_id=source.principal_id)
        assert job is not None
        reply = TelegramCoreReply(source.conversation_id, source.message_id, acknowledgement.text,
                                  hashlib.sha256(acknowledgement.text.encode()).hexdigest())
        prepared = telegram.prepare_reply(job, reply, now=clock[0])
        claimed = telegram.claim_delivery(prepared, now=clock[0])
        assert claimed is not None
        telegram.acknowledge_delivery(claimed, acknowledgement.message_id, now=clock[0])

    first = message(1, "Laat een onderzoeker de tuinkalender vergelijken")
    command(first)
    research = store.list_owned(**service._owner)[0].spec
    claim = store.claim_next(worker_id="worker:isolated", release=_release(research), now=NOW + timedelta(seconds=2))
    assert claim is not None
    call = store.start_call(claim, now=NOW + timedelta(seconds=3))
    assert call is not None
    assert runtime.respond(message(4, "Hoeveel is twee plus twee?")).text == "Vier."
    document = message(5, "Vergelijk de documenten")
    task = start_digital(document)
    running = store.load(research.work_id, **service._owner)
    assert running.state == "call_started" and not running.stop_requested_at
    current = message(6, "Is het gelukt?")
    assert resolve(current, principal_binding_id=binding)
    assert "wachtrij" in command(current)
    # A local Telegram-only exchange cannot be silently skipped to find a task.
    local = message(6, "Controleer de camera")
    delivered(local, message(6, "De camera is bereikbaar."), 990)
    assert not resolve(message(7, "Is het gelukt?"), principal_binding_id=binding)
    assert command(message(7, "Is het gelukt?")) == "Welke opdracht bedoel je?"
    assert not resolve(replace(current, conversation_id="telegram:202", message_id="telegram:202:6"),
                                principal_binding_id=binding)
    output = "De tuinkalender is bijgewerkt."
    finished = NOW + timedelta(seconds=6)
    result = DelegatedWorkResult.model_validate(dict(contract="DelegatedWorkResult/v1", schema_version=1,
        work_id=research.work_id, call_id=call.call_id, output=output,
        output_sha256=hashlib.sha256(output.encode()).hexdigest(), spec_sha256=research.sha256,
        usage=_usage().to_payload(), completed_at=finished.strftime("%Y-%m-%dT%H:%M:%SZ")))
    store.record_success(call, result, now=finished)
    assert output in command(message(7, "Toon het resultaat van mijn onderzoek"))
    assert research.work_id in command(message(8, "Hoe staat mijn onderzoek ervoor?"))
    assert "documenten" not in command(message(9, "Toon mijn onderzoeken"))

    budget = message(10, "Vergelijk de begrotingen")
    other = start_digital(budget)
    foreground = message(11, "En wat gaan we eten?")
    journal.admit(foreground)
    assert not resolve(message(12, "Is het gelukt?"), principal_binding_id=binding)
    stop = message(12, "Stop deze opdracht", document)
    reply = runtime.respond(stop)
    journal.ensure_running(foreground)
    assert store.load(task, **service._owner).state == "stopped"
    assert store.load(other, **service._owner).state == "admitted"
    assert runtime.respond(stop) == reply
    assert "documenten" in reply.text
    assert output in command(message(13, "Toon het resultaat van mijn onderzoek", first))
    unrelated = message(13, "Onbekend bericht")
    runtime.respond(message(14, "/stop", unrelated))
    journal.ensure_running(foreground)
    assert store.load(other, **service._owner).state == "admitted"

    newer = message(15, "Andere vraag")
    journal.admit(newer)
    runtime.respond(message(16, "/stop", foreground))
    journal.ensure_running(newer)
    with pytest.raises(ConversationStopped):
        journal.ensure_running(foreground)


    # A Telegram reply to Eva’s acknowledgement has a different provider id.
    # A second chat can reuse the same numeric message ids.
    ack = message(17, "Ik ga ermee aan de slag.")
    delivered(budget, ack, 701)
    neighbour = replace(budget, conversation_id="telegram:202", message_id="telegram:202:10",
                        text="Bekijk de andere map")
    sibling = start_digital(neighbour)
    delivered(neighbour, replace(ack, conversation_id="telegram:202", message_id="telegram:202:17"), 702)
    followup = message(18, "Is het al gelukt?", ack)
    assert service.active_work_metadata(followup)["reply_work_id"] == other
    assert resolve(followup, principal_binding_id=binding)
    assert "wachtrij" in command(followup)
    assert not resolve(followup, principal_binding_id=None)
    assert output == command(message(18, "Is het gelukt?", first))
    assert not resolve(message(18, "Is het gelukt? Doe het opnieuw.", first),
                                principal_binding_id=binding)
    context = PostgresDelegatedWorkActions(delegated_engine, service).active_context(followup)
    assert other in context[0] and sibling not in context[0]
    assert "reply_work_id" not in service.active_work_metadata(message(19, "Wat is het weer?"))
    assert followup.reply_context is not None
    reverse = replace(followup, conversation_id="telegram:202", message_id="telegram:202:18",
                      reply_context=replace(followup.reply_context, source_ref="telegram:202:17"))
    assert service.active_work_metadata(reverse)["reply_work_id"] == sibling
    by_reply = message(20, "/stop", ack)
    first_stop = runtime.respond(by_reply)
    assert "begrotingen" in first_stop.text
    assert store.load(other, **service._owner).state == "stopped"
    assert store.load(sibling, **service._owner).state == "admitted"
    journal.ensure_running(newer)

    # A retried Telegram update cannot cancel a later explicit resume.
    resumed = service.execute("resume", message(21, "Hervat de begrotingen"), work_id=other,
                              request_key="explicit-resume")["work"]["work_id"]
    assert runtime.respond(by_reply) == first_stop
    assert store.load(resumed, **service._owner).state == "admitted"
    assert store.load(sibling, **service._owner).state == "admitted"
    assert "reply_work_id" not in service.active_work_metadata(followup)  # two generations

    # Lookahead can stop the foreground after admission but before committing
    # its acknowledgement. The accepted task still exists when the stop arrives.
    admitting = message(22, "Vergelijk de offertes")
    journal.admit(admitting)
    admitted = service.execute("digital", admitting, task=admitting.text, request_key="handoff")["work"]
    targeted = message(23, "/stop", admitting)
    journal.request_turn_stop(admitting, request_message_id=targeted.message_id)
    runtime.respond(targeted)
    assert store.load(admitted["work_id"], **service._owner).state == "stopped"
    assert store.load(resumed, **service._owner).state == "admitted"
    journal.ensure_running(newer)

    clock[0] += timedelta(days=8)
    assert service.replied_work(reverse) == ()
    assert service.active_work_metadata(followup) == {"jobs": [], "truncated": False}
    assert service.list_research(first) == ()
    assert service.research_id(first) is None


def test_owner_proof_checks_and_locks_both_live_rows_in_one_read(delegated_engine):
    import sqlalchemy as sa
    from sqlalchemy.event import listen
    from sqlalchemy.exc import OperationalError
    from eva.adapters.postgres.delegated_work import principal_bindings, principals

    _, service, *_ = _private_work_fixture(delegated_engine, "work-proof-lock")
    store = service.store
    with delegated_engine.connect() as current, delegated_engine.connect() as other:
        store._scope(current)
        statements = []
        listen(current, "before_cursor_execute", lambda *args: statements.append(args[2]))
        store._validate_owner_binding(current, **service._owner)
        assert len(statements) == 1
        locks = (
            sa.select(principals.c.principal_id).where(
                principals.c.principal_id == service.owner_principal_id).with_for_update(nowait=True),
            sa.select(principal_bindings.c.principal_id).where(
                principal_bindings.c.principal_binding_id == service.principal_binding_id).with_for_update(nowait=True),
        )
        for lock in locks:
            store._scope(other)
            with pytest.raises(OperationalError) as failure:
                other.execute(lock)
            assert getattr(failure.value.orig, "sqlstate", None) == "55P03"
            other.rollback()
        current.rollback()
        store._scope(other)
        assert all(other.scalar(lock) == service.owner_principal_id for lock in locks)


def test_named_result_uses_the_assigned_subject_and_same_execution_only(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from eva.adapters.postgres import work_source_retention
    from eva.adapters.postgres.work_reply import named_owner_work
    from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec

    turn = ConversationTurn.private("tenant:test", "installation:test", "owner", "dashboard:test",
        "wall:1", "Is de begroting klaar?", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    original = replace(turn, conversation_id="telegram:101", message_id="telegram:101:1",
                       text="Controleer de plattegrond. Laat de begroting nog even liggen.")
    monkeypatch.setattr(work_source_retention, "retained_source_guard",
                        lambda *args, **kwargs: nullcontext(original))
    spec = DelegatedDigitalWorkSpec.model_construct(
        source=SimpleNamespace(principal_id="owner", conversation_id=original.conversation_id),
        source_ingress_sha256="a" * 64, task="Controleer de plattegrond",
        deadline=(NOW - timedelta(seconds=1)).isoformat(),
        work_id="work:one", execution_id="work:one", generation=1, parent_task_id="chat:one")
    first = SimpleNamespace(spec=spec, state="stopped", updated_at=NOW)
    resumed = SimpleNamespace(spec=spec.model_copy(update={
        "generation": 2, "parent_task_id": spec.work_id, "work_id": "work:two"}),
        state="succeeded", created_at=NOW, updated_at=NOW, result=SimpleNamespace(output="De begroting is niet bekeken."))
    rows = [resumed]
    service = SimpleNamespace(validate_authority=lambda turn: None,
                              named_work_candidates=lambda turn, topic: tuple(rows))

    def find(topic, principal="owner"):
        question = ConversationTurn.private(turn.tenant_id, turn.installation_id, principal,
            turn.conversation_id, turn.message_id, f"Is de {topic} klaar?", turn.occurred_at)
        return named_owner_work(service, question, topic, (original.conversation_id, turn.conversation_id))

    # The result-only hit names a topic excluded from the actual assignment.
    assert find("begroting") is None
    rows.append(first)
    assert find("plattegrond") is resumed
    assert find("plattegrond", "other") is None
    rows.reverse()
    assert find("PLATTEGROND") is resumed
    first.state = "admitted"
    assert find("plattegrond") is resumed
    resumed.created_at = NOW - timedelta(seconds=1)
    assert find("plattegrond") is None
    resumed.created_at = NOW
    first.state = "call_started"
    assert find("plattegrond") is None
    first.state = "stopped"
    sibling = spec.model_copy(update={"work_id": "work:three", "execution_id": "work:three"})
    rows.append(SimpleNamespace(spec=sibling, state="admitted", updated_at=NOW))
    assert find("plattegrond") is None
    rows.pop()
    resumed.spec = resumed.spec.model_copy(update={"parent_task_id": "work:unrelated"})
    assert find("plattegrond") is None
    resumed.spec = resumed.spec.model_copy(update={"parent_task_id": spec.work_id,
                                                  "source_ingress_sha256": "b" * 64})
    assert find("plattegrond") is None


def test_named_work_checks_owner_and_fences_source_without_extra_transactions(delegated_engine):
    import sqlalchemy as sa
    import sqlalchemy.event as events

    from eva.adapters.postgres.delegated_work import DelegatedWorkConflict, principal_bindings
    from eva.adapters.postgres.work_reply import named_owner_work

    _, service, _, _, message, start_digital = _private_work_fixture(delegated_engine, "named-locks")
    identifier = start_digital(message(1, "Controleer de afspraak"))
    question = message(2, "Hoe staat het met de afspraak?")
    transactions, locks = [], []

    def observe(connection, cursor, statement, parameters, context, executemany):
        tx = connection.get_transaction()
        if tx not in transactions:
            transactions.append(tx)
        if "pg_advisory_xact_lock(" in statement or "lock_conversation_source(" in statement:
            locks.append(tx)

    events.listen(delegated_engine, "before_cursor_execute", observe)
    try:
        found = named_owner_work(service, question, "afspraak", (question.conversation_id,))
    finally:
        events.remove(delegated_engine, "before_cursor_execute", observe)
    assert found and found.spec.work_id == identifier
    # Candidate listing, retention fence, journal, source authority and final recheck.
    assert len(transactions) <= 5
    assert len(locks) == 2 and locks[0] is locks[1]

    other = ConversationTurn.private(question.tenant_id, question.installation_id, "guest",
        question.conversation_id, "guest:2", question.text, question.occurred_at)
    with pytest.raises(DelegatedWorkConflict):
        service.named_work_candidates(other, "afspraak")
    with delegated_engine.begin() as connection:
        connection.execute(sa.update(principal_bindings).where(
            principal_bindings.c.tenant_id == service.store.scope.tenant_id,
            principal_bindings.c.principal_binding_id == service.principal_binding_id,
        ).values(status="revoked"))
    with pytest.raises(DelegatedWorkConflict):
        service.named_work_candidates(question, "afspraak")


def test_dashboard_room_followup_cannot_jump_hidden_or_tied_events(delegated_engine):
    from eva.adapters.local_tokenizer import native_text

    _, service, journal, _, message, _ = _private_work_fixture(delegated_engine, "dashboard-room")

    def question(second, words="En de luchtvochtigheid?", *, guest=False):
        source = message(second, words)
        principal = "guest-room-visitor" if guest else source.principal_id
        return ConversationTurn.private(source.tenant_id, source.installation_id, principal,
            f"dashboard:{service.principal_binding_id}", f"dashboard:{second}", words, source.occurred_at)

    def read(second, area="woonkamer"):
        turn = question(second, f"Hoe warm is het in de {area}?")
        journal.admit(turn)
        journal.commit_reply(turn, GroundedReply(turn.conversation_id, turn.message_id,
            "Daar is het nu 19 graden.", (), turn.occurred_at, "core:room-measurement"))
        return turn

    def subject(turn):
        recent = journal.recent(turn, exclude_message_id=turn.message_id)
        return native_text().room_reference(turn, recent, turn.text)

    read(1)
    assert subject(question(2)) == ("woonkamer", True)
    hidden = read(3, "keuken")
    journal.erase_message_content(principal_id=hidden.principal_id, message_id=hidden.message_id,
                                  operation_sha256="b" * 64, erased_at=NOW + timedelta(seconds=4))
    assert subject(question(5)) is None
    read(6)
    journal.admit(question(7, "Hoi", guest=True))
    assert subject(question(8)) is None
    latest = read(9)
    journal.admit(replace(question(10, "Hoi"), occurred_at=latest.occurred_at))
    assert subject(question(11)) is None
    read(12, "keuken")
    assert subject(question(13)) == ("keuken", True)


def test_dashboard_followup_reads_only_the_immediately_preceding_pair(delegated_engine):
    from sqlalchemy import event

    from eva.adapters.postgres.work_reply import previous_dashboard_topic

    _, service, journal, _, message, _ = _private_work_fixture(delegated_engine, "dashboard-followup")
    dashboard = f"dashboard:{service.principal_binding_id}"

    def question(second, words="Is het gelukt?", *, guest=False):
        source = message(second, words)
        principal = "guest-room-visitor" if guest else source.principal_id
        return ConversationTurn.private(source.tenant_id, source.installation_id, principal,
            dashboard, f"dashboard:{second}", words, source.occurred_at)

    def status(second, *, delay=0):
        turn = question(second, "Hoe staat het met de plattegrond?")
        answered_at = (NOW + timedelta(seconds=second + delay)).strftime("%Y-%m-%dT%H:%M:%SZ")
        journal.admit(turn)
        journal.commit_reply(turn, GroundedReply(turn.conversation_id, turn.message_id,
            "De plattegrond staat klaar.", (), answered_at, "core:private-task"))
        return turn

    status(1, delay=1)
    journal.admit(message(2, "Op een ander kanaal"))
    current = question(3)
    journal.admit(current)
    statements = []

    def observe(connection, cursor, statement, *args):
        if "operational_events" in statement:
            statements.append(statement)

    event.listen(delegated_engine, "before_cursor_execute", observe)
    try:
        assert previous_dashboard_topic(service, current) == ("plattegrond", NOW + timedelta(seconds=1))
    finally:
        event.remove(delegated_engine, "before_cursor_execute", observe)
    assert len(statements) == 1 and statements[0].startswith("SELECT")
    assert previous_dashboard_topic(service, replace(current, installation_id="installation:other")) is None
    assert previous_dashboard_topic(service, question(3, guest=True)) is None
    assert previous_dashboard_topic(service, message(3, "Is het gelukt?")) is None
    assert previous_dashboard_topic(service, replace(current, occurred_at=question(1).occurred_at)) is None
    assert previous_dashboard_topic(service, replace(current, occurred_at=question(302).occurred_at)) is None
    # Even a guest's incomplete turn interrupts the most recent owner exchange.
    status(4)
    journal.admit(question(5, "Hoi", guest=True))
    assert previous_dashboard_topic(service, question(6)) is None
    # The competing ingress sorts after both same-second events of the status.
    named = status(7)
    journal.admit(replace(question(0), occurred_at=named.occurred_at))
    assert previous_dashboard_topic(service, question(8)) is None
    # A redacted exchange may not disappear and expose an earlier topic.
    status(9)
    erased = status(10)
    journal.erase_message_content(principal_id=erased.principal_id, message_id=erased.message_id,
                                  operation_sha256="b" * 64, erased_at=NOW + timedelta(seconds=11))
    assert previous_dashboard_topic(service, question(12)) is None


def test_wall_follows_only_a_unique_current_owner_task_from_another_channel(delegated_engine):
    from types import SimpleNamespace

    from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience
    from eva.application.work_result_presentation import UNCONFIRMED_WORK
    from eva.bootstrap.delegated_work_commands import wall_task_reply
    from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult

    runtime, service, journal, clock, message, start_digital = _private_work_fixture(
        delegated_engine, "wall-status-owner")
    store, binding = service.store, service.principal_binding_id
    dashboard = f"dashboard:{binding}"
    sources = SimpleNamespace(_owner=service.owner_principal_id, _binding=binding, owner_identity=lambda **kw: {},
                              _private_channels=lambda turn: (dashboard, "telegram:101"))
    setattr(runtime, "private_person_memory_sources", lambda pid: sources)
    first = start_digital(message(1, "Maak de plattegrond zichtbaar"))
    assert service.digital_profile is not None
    claim = store.claim_next(worker_id="worker:isolated", release=service.digital_profile.release,
                             now=NOW + timedelta(seconds=2))
    assert claim is not None and claim.spec.work_id == first
    call = store.start_call(claim, now=NOW + timedelta(seconds=3))
    assert call is not None
    output = "De [plattegrond](https://example.invalid/map) is ingesteld. De zichtbaarheid is onbevestigd."
    clock[0] = NOW + timedelta(seconds=4)
    result = DelegatedDigitalWorkResult.model_validate(dict(
        contract="DelegatedDigitalWorkResult/v4", schema_version=4, work_id=first,
        call_id=call.call_id, spec_sha256=call.spec.sha256, output=output,
        output_sha256=hashlib.sha256(output.encode()).hexdigest(), usage=_usage().to_payload(),
        completed_at=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ")))
    store.record_success(call, result, now=clock[0])
    budget_request = message(5, "Vergelijk de begrotingen")
    budget_id = start_digital(budget_request)
    prefix = "[Stemherkenning: geverifieerde spreker is Test (89% stemmatch)] "
    question = replace(message(6, prefix + "Is de plattegrond gelukt?"),
                       conversation_id=dashboard, message_id="wall:6")
    saved = []
    answer = wall_task_reply(runtime, question, remember=saved.append)
    assert answer and "ingesteld" in answer and "onbevestigd" in answer
    assert "https://" not in answer
    assert len(saved) == 1
    again = replace(question, text=prefix.replace("89%", "91%") + "Hoe staat het ermee?")
    assert wall_task_reply(runtime, again, spoken_reference=saved[0]) == answer
    assert wall_task_reply(runtime, replace(again, text=again.text.replace("Test", "Ander")),
                           spoken_reference=saved[0]) is None
    assert wall_task_reply(runtime, question, spoken_reference=saved[0]) is None
    assert wall_task_reply(runtime, again, spoken_reference=(*saved[0][:2], "other")) == UNCONFIRMED_WORK
    assert wall_task_reply(runtime, replace(question, text=prefix + "Is het gelukt met de plattegrond?")) == answer
    runtime._dashboard_owner_principal_id = service.owner_principal_id
    runtime._dashboard_principal_binding_id = binding
    typed = replace(question, message_id="dashboard:6", text="Hoe staat het met de plattegrond?")
    assert wall_task_reply(runtime, typed) is None  # The host voice endpoint still requires a speaker.
    from eva.application.private_voice_effects import private_voice_effect_scope
    with private_voice_effect_scope(typed, lambda: None):
        assert wall_task_reply(runtime, typed, owner_channel=True) is None
    typed_answer = wall_task_reply(runtime, typed, owner_channel=True)
    assert typed_answer and "ingesteld" in typed_answer and "onbevestigd" in typed_answer
    assert wall_task_reply(runtime, replace(typed, message_id="wall:6"), owner_channel=True) is None
    assert wall_task_reply(runtime, replace(typed, text=typed.text + " Probeer opnieuw."), owner_channel=True) is None
    commands = DelegatedWorkConversationCommands(service=service)
    plan = commands.prepare(message(6, "Wat is de status van de plattegrond?"), principal_binding_id=binding)
    selected = plan() if plan else None
    assert selected and selected.text == typed_answer
    assert commands.prepare(message(6, "Hoe ver ben je met de plattegrond?"), principal_binding_id=None) is None
    for words in ("Is de plattegrond gelukt?", prefix + "Is de plattegrond gelukt? Doe het opnieuw.",
                  prefix + "Is het gelukt met de lichtscène?"):
        assert wall_task_reply(runtime, replace(question, text=words)) is None
    guest = replace(question, conversation_id="household:home:conversation:test",
                    message_id="household:home:conversation:test:request:1",
                    audience=MemoryAudience.household(
                        principal_id=question.principal_id, household_id="home",
                        consent_ref=HouseholdConsentReference(question.principal_id, "home", "household-consent:test")))
    assert wall_task_reply(runtime, guest) is None
    sources._private_channels = lambda turn: (dashboard,)
    assert wall_task_reply(runtime, question) is None
    sources._private_channels = lambda turn: (dashboard, "telegram:101")
    assert len(store.list_owned(**service._owner)) == 2
    assert store.load(first, **service._owner).state == "succeeded"
    budget_question = replace(question, text=prefix + "Is het gelukt met de begrotingen?")
    assert "wachtrij" in (wall_task_reply(runtime, budget_question) or "")
    named = replace(typed, text="Hoe staat het met de begrotingen?")
    journal.admit(named)
    queued = wall_task_reply(runtime, named, owner_channel=True)
    assert queued and "wachtrij" in queued
    journal.commit_reply(named, GroundedReply(named.conversation_id, named.message_id,
        queued, (), named.occurred_at, "core:private-task"))
    start_digital(message(7, "Controleer de plattegrond van de schuur"))
    assert wall_task_reply(runtime, replace(question, occurred_at=message(8, "Vraag").occurred_at)) is None
    service.execute("stop", message(9, "Stop de begrotingen"), work_id=budget_id, request_key="stop-budget")
    followup = replace(message(10, "Is het gelukt?"), conversation_id=dashboard, message_id="dashboard:10")
    journal.admit(followup)
    updated = wall_task_reply(runtime, followup, owner_channel=True)
    assert updated and "gestopt" in updated and "wachtrij" not in updated
    assert store.load(budget_id, **service._owner).state == "stopped"
    journal.commit_reply(followup, GroundedReply(followup.conversation_id, followup.message_id,
        updated, (), followup.occurred_at, "core:private-task"))
    service.execute("resume", message(11, "Hervat de begrotingen"), work_id=budget_id, request_key="resume-budget")
    current = replace(budget_question, occurred_at=message(12, "Vraag").occurred_at, message_id="wall:12")
    assert "wachtrij" in (wall_task_reply(runtime, current) or "")
    from eva.adapters.postgres.work_reply import named_owner_work
    resumed = named_owner_work(service, current, "begrotingen", (dashboard, "telegram:101"),
                               before=datetime.fromisoformat(named.occurred_at))
    assert resumed and resumed.spec.generation == 2 and resumed.state == "admitted"
    assert wall_task_reply(runtime, budget_question) is None  # The resume postdates this question.
    quoted = message(13, "Is het gelukt?", budget_request)
    status = DelegatedWorkConversationCommands(service=service).handle(quoted, principal_binding_id=binding)
    assert status and "wachtrij" in status.text
    assert len(service.replied_work(quoted)) == 2  # A stop still requires an unambiguous target.

    # Only the previous exchange remains for an old assignment. A newly
    # admitted task with the same name must not take over that reference.
    older = replace(message(14, "Hoe staat het met de tuinkalender?"),
                    conversation_id=dashboard, message_id="dashboard:14")
    journal.admit(older)
    journal.commit_reply(older, GroundedReply(older.conversation_id, older.message_id,
        "De tuinkalender is klaar.", (), older.occurred_at, "core:private-task"))
    start_digital(message(15, "Werk de tuinkalender bij voor het volgende jaar"))
    unrelated = replace(message(16, "Is het gelukt?"), conversation_id=dashboard, message_id="dashboard:16")
    journal.admit(unrelated)
    assert wall_task_reply(runtime, unrelated, owner_channel=True) == UNCONFIRMED_WORK
    explicit = replace(message(17, older.text), conversation_id=dashboard, message_id="dashboard:17")
    assert "wachtrij" in (wall_task_reply(runtime, explicit, owner_channel=True) or "")


def test_private_retrieval_of_voice_work_never_publishes_to_the_wall(delegated_engine, tmp_path, monkeypatch):
    """Check neutral wall status and private HTTP access using one voice-origin result."""
    from uuid import uuid4

    import sqlalchemy as sa
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.adapters.api.dashboard_work import install_dashboard_work
    from eva.bootstrap import private_followup
    from tests.api.test_appliance_wizard import _paired_client, _service
    from tests.api.test_dashboard_work import FIXTURE_TOKEN, owner_work_headers
    from tests.postgres.test_delegated_work_store import principal_bindings
    from tests.postgres.test_private_work_return import setup, start, succeed

    service, voice, clock = setup(delegated_engine, "wall-private-progress")
    appliance = _service(tmp_path)
    wall = _paired_client(appliance)
    hub = appliance._integration_hub()
    monkeypatch.setattr(private_followup, "guest_present", lambda: appliance._load_state()["guest_mode_active"])
    runtime = object.__new__(PostgresHindsightMemoryRuntime)
    runtime._delegated_work_owner_service = service
    runtime._runtime_tenant_id = voice.tenant_id
    runtime._runtime_installation_id = voice.installation_id
    runtime._dashboard_owner_principal_id = service.owner_principal_id
    runtime._dashboard_principal_binding_id = service.principal_binding_id
    app = FastAPI()
    install_dashboard_work(app, access=DashboardAccess(FIXTURE_TOKEN), runtime=runtime)
    private = TestClient(app, client=("127.0.0.1", 51000))
    spec = start(service, voice)
    task = hub.start_task_entry(prompt="PrivateFixtureQuestion", channel="wand")

    def snapshot(*forbidden):
        response = wall.get("/internal/v1/appliance/wall-dashboard/snapshot")
        assert response.status_code == 200 and response.json()["live_tasks"]["items"]
        for value in ("PrivateFixture", "Research with sources", spec.work_id, voice.principal_id, *forbidden):
            assert value not in response.text

    def read(operation="result", **extra):
        url = "/internal/v1/dashboard/work/" + operation
        data = {} if operation == "privacy" else {"work_id": spec.work_id, **extra}
        return private.post(url, headers=owner_work_headers("POST", url), json=data)

    snapshot()
    assert read("privacy").status_code == 200
    assert read("get").json()["work"]["state"] == "admitted"
    saved = succeed(service.store, spec)
    clock[0] += timedelta(seconds=4)
    hub.finish_task_entry(task, outcome=saved.output)
    snapshot(saved.output)
    assert read(principal_id=voice.principal_id).status_code == 422
    appliance.set_guest_mode(enabled=True)
    assert read().status_code == 403
    snapshot(saved.output)
    appliance.set_guest_mode(enabled=False)
    response = read()
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["work"]["result"]["output"] == saved.output
    snapshot(saved.output)

    # A stale dashboard grant for the same person cannot borrow the service's current grant.
    runtime._dashboard_principal_binding_id = uuid4()
    assert read("privacy").status_code == 403
    assert read("context").status_code == 503
    stale = read()
    assert stale.status_code in {403, 422, 503} and saved.output not in stale.text
    runtime._dashboard_principal_binding_id = service.principal_binding_id
    original = service.execute

    def change_grant(*args, **kwargs):
        result = original(*args, **kwargs)
        runtime._dashboard_principal_binding_id = uuid4()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(service, "execute", change_grant)
        changed = read()
        assert changed.status_code == 503 and saved.output not in changed.text
    runtime._dashboard_principal_binding_id = service.principal_binding_id
    with delegated_engine.begin() as conn:
        conn.execute(sa.update(principal_bindings).where(
            principal_bindings.c.principal_binding_id == service.principal_binding_id).values(status="revoked"))
    revoked = read()
    assert revoked.status_code in {403, 422, 503} and saved.output not in revoked.text
    snapshot(saved.output)

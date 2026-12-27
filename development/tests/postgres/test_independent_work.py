"""One private list, separate queue identities and narrowed source-bound grants."""
import asyncio
from dataclasses import replace
import hashlib
from pathlib import Path

import pytest

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.application.background_execution import (
    BackgroundExecutionScope, authorize_background_dispatch, background_execution, background_execution_namespace,
)
from eva.application.conversation import (
    ConversationActionCall, ConversationActionInputRejected, ConversationActionReceipt, ConversationTurn, LivingConversation,
)
from eva.application.independent_work import group_request, independent_items
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_delegated_work_store import _id, _seed_authority
from tests.postgres.test_scheduled_failure_return import database as database

ITEMS = ("Onderzoek de levensduur van kurk", "Vergelijk de isolatiewaarden van wol", "Onderzoek warmtepompen in Europa")
LIVE_READS = ("save_work_progress", "research_current_options", "read_home_assistant_inventory", "read_own_component_source")


def message(label, text):
    return ConversationTurn.private("tenant:" + label, "installation:" + label, str(_id(label, "principal")),
        "telegram:101", "telegram:101:1", text, NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))


@pytest.mark.parametrize("text", [
    "Onderzoek: fruit in Zweden; groenten in Spanje",
    "Doe parallel: Onderzoek de appels; onderzoek daarna peren",
    "Doe parallel: Onderzoek de appels; onderzoek de appels!",
    "Doe parallel: Onderzoek de appels; bereken de oogst; stuur een mail",
    "Doe parallel: Onderzoek de appels; publiceer het rapport",
    "Doe parallel: Onderzoek de appels; Gebruik dat resultaat",
    "Doe niet parallel: Onderzoek de appels; bekijk de peren",
    "In parallel: research cork; then summarize it",
    "Doe parallel: " + ";".join("Onderzoek nummer " + str(i) for i in range(7)),
    "Wat vind je van mijn lijst?\n1. Onderzoek steenkool\n2. Vergelijk zand",
    "1. Onderzoek kersen\n2. Vergelijk peren\n3. Publiceer het rapport",
    "- Onderzoek druiven\n- Controleer daarna de kwaliteit",
    "1. Onderzoek kersen\n3. Vergelijk peren",
    "Bespreek deze keuzes:\n- Onderzoek fruit\n- Controleer de markt",
    "- Onderzoek prijzen van appels\n- Controleer de prijzen en sla ze op",
    "1. Onderzoek kersen\n2. Vergelijk op basis van stap 1 de prijzen",
    "Onderzoek parallel de isolatie van kurk\nVergelijk de prijs van bamboe\nOnderzoek katoen",
    "Doe parallel, uitsluitend voor Nederland en onder €50:\n- Onderzoek de goedkoopste isoleerflessen\n- Zoek de beste rugzak",
    "Onderzoek alleen Nederlandse aanbieders:\n1. Onderzoek kersen\n2. Vergelijk peren",
    "Doe parallel:\n1. Onderzoek bloemen\n3. Vergelijk planten",
    "1. Producten in de winkel\n2. Prijzen in het buitenland",
])
def test_keep_other_messages_on_the_ordinary_route(text):
    assert not independent_items(message("scope", text))


@pytest.mark.parametrize("interrupted,partial", [(False, False), (True, False), (False, True)])
def test_private_group_admission_and_recovery(database, interrupted, partial, monkeypatch):
    label = f"group-{int(interrupted)}-{int(partial)}"
    scope, _, binding = _seed_authority(database, label)
    store = PostgresDelegatedWorkStore(database, scope)
    journal = PostgresConversationJournal(database, scope)
    source = "bootstrap/delegated_digital_runner.py"
    root = Path(__file__).resolve().parents[3] / "src/eva"
    profile = DelegatedDigitalProfile("model:controlled", "a" * 64, "b" * 64,
        (*LIVE_READS, "use_connector_tool", "send_telegram_message", "save_workspace_document"),
        ((source, hashlib.sha256((root / source).read_bytes()).hexdigest()),),
        maximum_response_input_tokens=8192, maximum_response_output_tokens=500)
    service = DelegatedWorkOwnerService(store, owner_principal_id=_id(label, "principal"),
        principal_binding_id=binding, clock=lambda: NOW, digital_profile=profile)
    provider = PostgresDelegatedWorkActions(database, service)
    actions = PostgresConversationActions(database, external_tools=(provider,))
    turn = message(label, ("Doe parallel: " + "; ".join(ITEMS)) if interrupted else (
        "\n".join(f"{i}. {item}" for i, item in enumerate(ITEMS, 1)) if partial else "- " + "\n- ".join(ITEMS)))
    journal.admit(turn)

    def call(items):
        return ConversationActionCall("parallel-test", "start_digital_work", {
            "task": group_request(items), "acceptance_message": None, "prior_work_id": None})

    with pytest.raises(ConversationActionInputRejected):
        provider.execute(turn, call(ITEMS[:2]))
    assert not store.list_owned(**service._owner)
    admissions = []
    execute = service.execute

    def controlled(operation, current, **options):
        if operation != "independent_digital":
            return execute(operation, current, **options)
        admissions.append(options["task"])
        if partial and options["task"] == ITEMS[1]:
            return {"status": "source_unavailable", "work": None}
        result = execute(operation, current, **options)
        if interrupted and len(admissions) == 2:
            raise RuntimeError("interrupted after queue insertion")
        return result

    monkeypatch.setattr(service, "execute", controlled)
    model = Model(lambda _, request: call(ITEMS))
    conversation = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model)
    if interrupted:
        with pytest.raises(RuntimeError, match="interrupted after queue insertion"):
            conversation.respond(turn)
        assert len(store.list_owned(**service._owner)) == 2
    answer = conversation.respond(turn)
    assert ("1 van de 3" if partial else "alle 3") in answer.text
    rows = store.list_owned(**service._owner)
    expected = ITEMS[:1] if partial else ITEMS
    assert {row.spec.task for row in rows} == set(expected)
    assert len({row.spec.work_id for row in rows}) == len(expected)
    assert len(model.calls) == 1
    assert group_request(ITEMS) in "\n".join(model.calls[0][1]["self_context"])
    for row in rows:
        assert isinstance(row.spec, DelegatedDigitalWorkSpec)
        assert set(row.spec.grant.capability_ids) == set(LIVE_READS)
        assert row.spec.work_id == row.spec.execution_id
        with background_execution(BackgroundExecutionScope(turn, row.spec.work_id, independent_task=row.spec.task)):
            assert turn.grounded_text == row.spec.task
            assert replace(turn, message_id="other").grounded_text == turn.text
    assert conversation.respond(turn).text == answer.text
    assert len(model.calls) == 1 and len(store.list_owned(**service._owner)) == len(expected)
    if not interrupted and not partial:
        monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
        monkeypatch.delenv("EVA_DELEGATED_WORKER_ID", raising=False)
        _exercise_workers(store, profile, turn)


def _exercise_workers(store, profile, turn):
    """The real runner and journals keep separate task inputs and effect namespaces."""
    reads = {}

    class Inventory:
        action_names = ("read_home_assistant_inventory",)

        def available_for(self, current):
            return True

        def active_context(self, current):
            return ()

        def pending(self, current, *, step_index):
            return None

        def execute(self, current, call, *, step_index):
            authorize_background_dispatch(current)
            key = background_execution_namespace(current)
            assert key and key not in reads and step_index == 0
            reads[key] = current.grounded_text
            return ConversationActionReceipt(call, {"status": "verified", "result": "controlled read"})

    def choose(current, request):
        assert current == turn and current.grounded_text in ITEMS
        for other in set(ITEMS) - {current.grounded_text}:
            assert other not in "\n".join(request["self_context"])
        if request["completed_action"] is None:
            return ConversationActionCall("read", Inventory.action_names[0], {})
        return "Inventaris gecontroleerd."

    failures = []
    for _ in ITEMS:
        claim = store.claim_next(worker_id="worker:isolated", release=profile.release, now=NOW)
        assert claim is not None
        call = store.start_call(claim, now=NOW)
        assert call is not None
        memory = _Memory()
        runner = DelegatedDigitalRunner(store, profile, source_loader=lambda source: turn, memory=memory,
            model=Model(choose), identity=IDENTITY, connector_tools=(Inventory(),), clock=lambda: NOW,
            failure_observer=lambda source, spec, error: failures.append(error))
        outcome = asyncio.run(runner.run(call.spec, call_id=call.call_id))
        assert outcome.status == "succeeded", (outcome, failures)
        assert memory.query is not None and call.spec.task in memory.query.query_text
        assert all(other not in memory.query.query_text for other in set(ITEMS) - {call.spec.task})
    assert set(reads.values()) == set(ITEMS)

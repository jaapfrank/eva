"""Owner admission and execution, with a temporary PostgreSQL store and an ephemeral Codex index."""
import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.application.conversation import ConversationTurn, ConversationActionCall, ConversationConflict
from eva.bootstrap import codex_work
from eva.adapters.connectors.codex_catalog import Catalog, Session
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_delegated_work_store import _id, _seed_authority
from tests.postgres.test_scheduled_failure_return import database as database


PROJECTS = ("garden", "maps", "sketch")
INSTRUCTION = "Werk in Codex verder aan garden, maps en sketch."
CAPABILITY = "continue_codex_session"


@pytest.fixture
def owner(database, monkeypatch):
    label = "codex-" + uuid4().hex
    scope, _, binding = _seed_authority(database, label)
    principal = _id(label, "principal")
    store = PostgresDelegatedWorkStore(database, scope)
    journal = PostgresConversationJournal(database, scope)
    source = "bootstrap/delegated_digital_runner.py"
    root = Path(__file__).resolve().parents[3] / "src/eva"
    profile = DelegatedDigitalProfile("model:controlled", "a" * 64, "b" * 64,
        ("save_work_progress", "read_own_component_source", CAPABILITY),
        ((source, hashlib.sha256((root / source).read_bytes()).hexdigest()),))
    service = DelegatedWorkOwnerService(store, owner_principal_id=principal,
        principal_binding_id=binding, private_bridge_principal_loader=lambda: "telegram:101",
        clock=lambda: NOW, digital_profile=profile)
    runtime = SimpleNamespace(_delegated_work_owner_service=service)
    sessions = {key: Session(str(_id(label, key)), "C:\\Fixtures\\" + key, "Plan " + key, None)
                for key in PROJECTS}
    monkeypatch.setattr(codex_work, "read_catalog", lambda: Catalog(tuple(sessions.values()), False))
    member = (None, str(principal), "Owner", "telegram:101", str(binding))
    monkeypatch.setattr(codex_work, "_member", lambda runtime, principal, now, turn: member)
    monkeypatch.setattr(codex_work, "guest_present", lambda: False)

    def unexpected(*args, **kwargs):
        pytest.fail("admission must not call a model or launch a local process")

    monkeypatch.setattr(PydanticConversationModel, "generate", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)

    def admit(text, channel="telegram:101"):
        turn = ConversationTurn.private("tenant:" + label, "installation:" + label, str(principal),
            channel, channel + ":1", text, NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        journal.admit(turn)
        return turn

    return SimpleNamespace(service=service, runtime=runtime, sessions=sessions,
        member=member, journal=journal, admit=admit, rows=lambda: store.list_owned(**service._owner))


def run_command(owner, turn):
    actions = codex_work.CodexSessionActions(lambda: owner.runtime)
    with codex_work.codex_scope(turn):
        result = actions.execute(turn, ConversationActionCall("read", codex_work.FIND, {}))
        refs = result.output["eligible_refs"]
        if not refs:
            return result
        return actions.execute(turn, ConversationActionCall("start", codex_work.CONTINUE, {"refs": refs}), step_index=1)


@pytest.mark.parametrize("single", (False, True))
def test_private_turn_is_idempotent_even_when_index_reorders(owner, single):
    channel = "dashboard:" + owner.member[4] if single else "telegram:101"
    turn = owner.admit("Ga in Codex door met sketch." if single else INSTRUCTION, channel)
    reply = run_command(owner, turn)
    expected = ("sketch",) if single else PROJECTS
    rows = owner.rows()
    ids = {row.spec.work_id for row in rows}
    assert reply.output["status"] == "admitted"
    assert len(rows) == len(ids) == len(expected)
    for project in expected:
        (row,) = [row for row in rows if row.spec.task.startswith(f"Codex · {project} · ")]
        assert row.state == "admitted"
        spec = row.spec
        assert isinstance(spec, DelegatedDigitalWorkSpec)
        assert spec.execution_id == spec.work_id
        assert spec.source.message_id == turn.message_id
        assert spec.grant.capability_ids == [CAPABILITY]
        assert turn.text in spec.task
        for session in owner.sessions.values():
            assert all(value not in repr(reply.output) and value not in spec.task
                       for value in (session.thread_id, session.cwd))
    owner.sessions["maps"] = owner.sessions.pop("maps")
    owner.journal.admit(turn)
    assert run_command(owner, turn).output == reply.output
    assert {row.spec.work_id for row in owner.rows()} == ids


def test_ordinary_digital_work_does_not_inherit_the_project_capability(owner):
    turn = owner.admit("Bekijk de recente projectwijzigingen.")
    owner.service.execute("digital", turn, request_key=turn.message_id, task=turn.text)
    (row,) = owner.rows()
    assert set(row.spec.grant.capability_ids) == {"save_work_progress", "read_own_component_source"}


@pytest.mark.parametrize("reason", ("guest", "binding", "channel", "duplicate_thread", "stale_source", "template"))
def test_invalid_context_cannot_schedule_even_part_of_the_request(owner, monkeypatch, reason):
    if reason == "guest":
        monkeypatch.setattr(codex_work, "guest_present", lambda: True)
    elif reason == "binding":
        monkeypatch.setattr(codex_work, "_member", lambda *args: (*owner.member[:4], str(uuid4())))
    elif reason == "duplicate_thread":
        owner.sessions["sketch"] = owner.sessions["maps"]
    elif reason == "stale_source":
        monkeypatch.setattr(codex_work, "read_catalog", lambda: Catalog(tuple(owner.sessions.values()), True))
    text = "/codex alle <opdracht>" if reason == "template" else INSTRUCTION
    turn = owner.admit(text, "telegram:102" if reason == "channel" else "telegram:101")
    if reason in ("guest", "binding", "channel"):
        with pytest.raises(ConversationConflict):
            run_command(owner, turn)
    else:
        assert run_command(owner, turn).output["status"] == "choices"
    assert not owner.rows()


def test_owner_cannot_accidentally_repeat_a_session(owner):
    turn = owner.admit("Ga verder in Codex met maps.")
    run_command(owner, turn)
    work_id = owner.rows()[0].spec.work_id
    revised = owner.service.execute("revise_digital", turn, request_key="revision",
        revision={"work_id": work_id, "instruction": "Bekijk de volgende wijziging."})
    assert revised["status"] == "not_resumable"
    current, = owner.rows()
    assert current.state == "admitted" and current.stop_requested_at is None
    owner.service.execute("stop", turn, request_key="stop", work_id=work_id)
    scheduled = owner.service.execute("schedule_resume", turn, request_key="schedule",
        schedule={"work_id": work_id, "run_at": "2027-01-03T19:00:00Z"})
    assert scheduled["status"] == "not_resumable"
    assert owner.service.execute("resume", turn, request_key="resume", work_id=work_id)["status"] == "not_resumable"
    assert len(owner.rows()) == 1


@pytest.mark.parametrize("changed", [False, True])
def test_three_private_worker_dispatches_do_not_mix_or_rebind(owner, monkeypatch, tmp_path, changed):
    import asyncio
    from contextlib import nullcontext
    import threading
    from eva.bootstrap import codex_handoff
    from eva.adapters.postgres.work_source_retention import TaskSourceLoader
    from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner
    from eva.operations.delegated_work_worker import DelegatedWorkWorker
    from tests.application.test_contact_model import IDENTITY, Model
    from tests.application.test_conversation import _Memory

    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    monkeypatch.delenv("EVA_DELEGATED_WORKER_ID", raising=False)
    turn = owner.admit(INSTRUCTION)
    run_command(owner, turn)
    service, calls, errors = owner.service, {}, []
    profile = service.digital_profile
    assert len(owner.rows()) == 3
    if changed:
        from dataclasses import replace
        owner.sessions["garden"] = replace(owner.sessions["garden"], thread_id=str(uuid4()))
    monkeypatch.setenv("EVA_CODEX_LOCAL_SESSIONS", "1")
    monkeypatch.setattr(codex_handoff, "discover", lambda client: codex_work.read_catalog())
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(codex_handoff, "guest_present", lambda: False)
    monkeypatch.setattr(codex_handoff, "HouseholdHeadSettings", lambda root: SimpleNamespace(
        status=lambda **kw: {"members": [{"principal_id": owner.member[1], "principal_binding_id": owner.member[4],
            "role": "gezinshoofd", "status": "active", "telegram_user_id": 101}]}))
    ready = threading.Barrier(2 if changed else 3, timeout=16)

    def transfer(client, project, instruction, execution_id, check, dispatch):
        check()
        assert instruction == INSTRUCTION
        assert project.name not in calls
        dispatch()
        calls[project.name] = execution_id
        ready.wait()
        check()
        return "Klaar in " + project.name

    monkeypatch.setattr(codex_handoff, "local_client", nullcontext)
    monkeypatch.setattr(codex_handoff, "continue_session", transfer)

    def report(current, request):
        assert current == turn
        receipt = request["completed_action"]
        assert receipt.call.name == CAPABILITY
        assert CAPABILITY not in request["available_actions"]
        data = receipt.output["operation_result"]
        assert data["turn_completed"] is True and not data["project_completion_verified"]
        assert data["final_message"] == "Klaar in " + data["project"]
        return data["final_message"]

    async def exercise():
        workers = []
        for i in range(3):
            runner = DelegatedDigitalRunner(service.store, profile, source_loader=TaskSourceLoader(service, None),
                memory=_Memory(), connector_tools=(), model=Model(report), identity=IDENTITY, clock=lambda: NOW,
                failure_observer=lambda source, spec, error: errors.append(error))
            workers.append(DelegatedWorkWorker(service.store, runner, worker_id=f"worker:example-{i}",
                                                release=profile.release, clock=lambda: NOW))
        status = await asyncio.gather(*(w.run_once() for w in workers))
        assert status.count("succeeded") == len(calls) == (2 if changed else 3), (status, errors)
        assert all(isinstance(e, ConversationConflict) for e in errors)
        assert await workers[0].run_once() == "idle"

    asyncio.run(exercise())
    assert set(calls) == (set(PROJECTS) - ({"garden"} if changed else set()))
    for project, execution in calls.items():
        row, = [r for r in owner.rows() if r.spec.work_id == execution]
        assert row.state == "succeeded"
        assert row.result.output == "Klaar in " + project

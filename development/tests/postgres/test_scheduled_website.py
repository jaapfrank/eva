"""Website sign-in through private scheduled work, with a disposable DB and a synthetic browser."""

import json
import socket
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import cast

import pytest
from tests.postgres.test_recurring_private_work import _runs, _start, _succeed, _view
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_scheduled_tool_nullability import configured, strict_arguments

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work_actions import (
    PostgresDelegatedWorkActions as Actions,
)
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.application.conversation import ConversationActionCall as Call
from eva.application.conversation import (
    ConversationActionInputRejected,
    ConversationConflict,
    GroundedReply,
)
from eva.application.memory_audience import MemoryAudience
from eva.bootstrap.work_watch import configured_watch_source
from eva.operations import website_session
from eva.operations.mcp_plugins.common import write_private_json
from eva.providers.mcp_owner_authority import McpOwnerAuthority
from eva.providers.procedure_reference_actions import ProcedureReferenceActions

URL = "https://reports.example.test/current"
TASK = "Bereken hoeveel pakketten er nog ontbreken tot honderd."
BASIS = "iedere vijf minuten"
STEP = timedelta(minutes=5)
ERROR = "synthetic-private-diagnostic"
CONTENT = "synthetic-private-value"


def _settle(scheduler):
    """Wait for the login thread, never advancing the fake scheduler clock."""
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        status = scheduler.run_once()
        if status != "idle":
            return status
        time.sleep(0.03)
    pytest.fail("The scheduled website check never finished")


@contextmanager
def _case(database, tmp_path, monkeypatch, label, *, repeat=False, goal=None):
    svc, original, clock = configured(database, "website-" + label)
    goal = goal or f"Lees {URL} na mijn aanmelding. {TASK}"
    if repeat:
        goal += f" Controleer {BASIS}. Meld alleen wijzigingen."
    turn = replace(original, message_id="website-request", text=goal)
    journal = PostgresConversationJournal(database, svc.conversation_scope)
    journal.admit(turn)

    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(
        "EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "work/model-providers")
    )
    path = tmp_path / "private/mcp-owner-mandate.json"
    write_private_json(
        path,
        {
            "contract": "OwnerConnectorMandate/v1",
            "mandate_id": "test",
            "tenant_id": turn.tenant_id,
            "installation_id": turn.installation_id,
            "owner_principal_id": turn.principal_id,
            "enabled": True,
            "public_https": True,
            "issued_at": "2020-01-01T00:00:00Z",
            "authorization_source": "test",
            "local_networks": [],
        },
    )

    def no_gateway():
        raise AssertionError("This test must never call a real connector")

    def restart():
        authority = McpOwnerAuthority(database, str(path))
        route = ProcedureReferenceActions(
            database,
            authority=authority,
            gateway_factory=no_gateway,
            authorize_turn=authority.authorize_turn,
        )
        svc.watch_source = configured_watch_source(
            database, SimpleNamespace(external_tools=(route,))
        )
        return ScheduledOwnerWork(svc)

    entered, release, finished = Event(), Event(), Event()
    calls = []
    page = SimpleNamespace(value=92, failed=False)
    resolve = socket.getaddrinfo

    def fake_dns(host, port, *args, **kwargs):
        if host == "reports.example.test":
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("93.184.216.34", 443),
                )
            ]
        return resolve(host, port, *args, **kwargs)

    def launch(profile: Path, url: str, *, interactive: bool, timeout: int) -> str:
        assert profile.is_relative_to(tmp_path) and url == URL and timeout > 0
        calls.append((profile, url, interactive))
        if interactive:
            profile.mkdir(mode=0o700, exist_ok=True)
            (profile / "Default").mkdir(mode=0o700)
            entered.set()
            try:
                if not release.wait(10):
                    raise AssertionError(
                        "The scheduler blocked waiting for owner input"
                    )
            finally:
                finished.set()
        if page.failed:
            raise ValueError(ERROR)
        return f"{CONTENT} — Beschikbare pakketten: {page.value}"

    monkeypatch.setattr(socket, "getaddrinfo", fake_dns)
    monkeypatch.setattr(website_session, "available", lambda: True)
    monkeypatch.setattr(website_session, "launch", launch)
    scheduler = restart()

    def plan(step=0, *, source=turn, **changes):
        spec: dict = {
            "task": TASK,
            "website_url": URL,
            "run_at": None,
            "after_login": None,
            "after_schedule_id": None,
            "after_work_id": None,
        }
        if repeat:
            spec.update(repeat_minutes=5, repeat_basis=BASIS)
        arguments = cast(dict, strict_arguments(spec))
        arguments["schedule"].update(changes)
        call = Call(f"website-{step}", "schedule_digital_work", arguments)
        return Actions(database, svc).execute(source, call, step_index=step).output

    def commit():
        journal.commit_reply(
            turn,
            GroundedReply(
                turn.conversation_id,
                turn.message_id,
                "Ik wacht op je aanmelding.",
                (),
                turn.occurred_at,
                "test",
            ),
        )

    def open_form():
        assert plan()["status"] == "verified"
        assert not calls
        commit()
        assert scheduler.run_once() == "idle"
        assert entered.wait(5)
        assert not _runs(svc)

    try:
        yield SimpleNamespace(**locals())
    finally:
        release.set()
        if entered.is_set():
            assert finished.wait(5)


def test_one_private_website_continuation_across_replay_and_restart(
    database, tmp_path, monkeypatch
):
    with _case(database, tmp_path, monkeypatch, "once") as c:
        receipt = c.plan()
        assert receipt["status"] == "verified"
        assert c.plan() == receipt
        assert (
            c.plan(1)["operation_result"]["schedule_id"]
            == receipt["operation_result"]["schedule_id"]
        )
        assert c.scheduler.run_once() == "idle"
        assert not c.calls
        c.commit()
        scheduler = c.restart()
        assert scheduler.run_once() == "idle" and c.entered.wait(5)
        assert scheduler.run_once() == "idle"
        assert not _runs(c.svc)
        assert _view(c.svc)["dependency"]["state"] == "waiting"
        c.release.set()
        assert _settle(c.restart()) == "dispatched"
        assert sum(interactive for _, _, interactive in c.calls) == 1
        assert all(
            profile.is_relative_to(tmp_path) and url == URL
            for profile, url, _ in c.calls
        )
        job = _start(c.svc, c.clock, _view(c.svc)["work_id"])
        assert job.spec.source.message_id == c.turn.message_id
        assert TASK in job.spec.task and CONTENT not in job.spec.task
        assert CONTENT not in json.dumps(_view(c.svc))
        context = "".join(website_session.context(job.spec, c.turn))
        assert f"{CONTENT} — Beschikbare pakketten: 92" in context
        other = replace(
            c.turn,
            principal_id="other-owner",
            audience=MemoryAudience.private_person(principal_id="other-owner"),
        )
        with pytest.raises(ValueError):
            website_session.context(job.spec, other)
        with pytest.raises(ValueError):
            website_session.context(
                job.spec, replace(c.turn, message_id="different-request")
            )
        different = job.spec.model_copy(
            update={"work_id": "work:different", "execution_id": "work:different"}
        )
        with pytest.raises((ValueError, FileNotFoundError)):
            website_session.context(different, c.turn)
        events = scheduler.timeline.events(_view(c.svc)["schedule_id"])
        assert all(CONTENT not in json.dumps(event.payload) for event in events)
        _succeed(c.svc, job, c.clock, "Er ontbreken 8 pakketten.")
        delivery = c.svc.private_return(c.turn, "poll")["result"]
        assert delivery["work_id"] == job.work_id
        assert delivery["output"] == "Er ontbreken 8 pakketten."
        assert c.svc.private_return(c.turn, "poll")["result"] is None
        assert c.restart().run_once() == "idle"
        assert len(_runs(c.svc)) == 1


@pytest.mark.parametrize("reason", ["failed", "cancelled", "revoked"])
def test_failed_or_interrupted_login_never_dispatches(
    database, tmp_path, monkeypatch, reason
):
    with _case(database, tmp_path, monkeypatch, reason) as c:
        c.open_form()
        if reason == "cancelled":
            c.scheduler.cancel(_view(c.svc)["schedule_id"])
        elif reason == "revoked":
            c.svc.watch_source.authority.stop(c.turn)
        else:
            c.page.failed = True
        c.release.set()
        assert c.finished.wait(5)
        if reason == "cancelled":
            assert c.restart().run_once() == "idle"
        else:
            assert _settle(c.restart()) == "blocked"
        assert not _runs(c.svc)
        assert ERROR not in json.dumps(_view(c.svc))
        assert c.restart().run_once() == "idle"
        assert len(c.calls) == 1


def test_private_website_watch_silent_until_real_change(
    database, tmp_path, monkeypatch
):
    with _case(database, tmp_path, monkeypatch, "watch", repeat=True) as c:
        c.open_form()
        c.release.set()
        assert _settle(c.restart()) == "unchanged"
        c.clock[0] += STEP
        assert _settle(c.scheduler) == "unchanged" and not _runs(c.svc)
        c.page.failed = True
        c.clock[0] += STEP
        assert _settle(c.restart()) == "watch_unavailable"
        assert not _runs(c.svc) and ERROR not in json.dumps(_view(c.svc))
        c.page.failed = False
        c.page.value = 73
        c.clock[0] += STEP
        assert _settle(c.restart()) == "dispatched"
        job = _start(c.svc, c.clock, _view(c.svc)["work_id"])
        assert TASK in job.spec.task and CONTENT not in job.spec.task
        snapshot = "".join(website_session.context(job.spec, c.turn))
        assert "melding bij een wijziging" in snapshot and "beginstand is al opgeslagen" in job.spec.task
        assert f"{CONTENT} — Beschikbare pakketten: 73" in snapshot
        assert f"{CONTENT} — Beschikbare pakketten: 92" not in snapshot
        _succeed(c.svc, job, c.clock, "Er ontbreken 27 pakketten.")
        c.clock[0] += STEP
        assert _settle(c.restart()) == "unchanged" and len(_runs(c.svc)) == 1
        assert sum(interactive for _, _, interactive in c.calls) == 1
        assert all(url == URL for _, url, _ in c.calls)
        assert CONTENT not in json.dumps(_view(c.svc))


def test_untrusted_or_ambiguous_destinations_cannot_open_a_browser(
    database, tmp_path, monkeypatch
):
    with _case(database, tmp_path, monkeypatch, "reject") as c:
        for change in (
            {"website_url": "http://reports.example.test/current"},
            {"website_url": "https://127.0.0.1/current"},
            {"website_url": URL + "?code=synthetic"},
            {"website_url": URL + "#access_token=synthetic"},
            {"website_url": "https://alias@reports.example.test/current"},
            {"after_login": "another"},
            {"watch": {"action_name": "use_vault_service", "pointer": "/data"}},
        ):
            with pytest.raises(ConversationActionInputRejected):
                c.plan(**change)
        with pytest.raises(ConversationConflict):
            c.plan(repeat_minutes=5, repeat_basis=BASIS)
        with pytest.raises(ConversationConflict):
            c.plan(source=replace(c.turn, conversation_id="telegram:-123"))
        assert c.scheduler.list()["schedules"] == []
        assert not c.calls and not _runs(c.svc)


@pytest.mark.parametrize("hidden", [False, True])
def test_website_runner_finishes_from_private_observation_without_another_tool(
    database, tmp_path, monkeypatch, hidden
):
    import asyncio
    import re

    from eva.adapters.projection.hindsight import HindsightMemoryEngine
    from eva.application.conversation import (
        ConversationModelResult,
        ConversationModelUsage,
        IdentityProfile,
    )
    from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner

    with _case(database, tmp_path, monkeypatch, f"runner-{hidden}") as c:
        c.open_form()
        c.release.set()
        assert _settle(c.restart()) == "dispatched"
        work = _start(c.svc, c.clock, _view(c.svc)["work_id"])
        observations = []

        class Memory:
            def recall_for_presence(self, query):
                return HindsightMemoryEngine._empty_presence(query)

        class Model:
            def generate(
                self,
                source,
                identity,
                memory,
                recent_messages,
                *,
                self_context=(),
                completed_action=None,
                **kwargs,
            ):
                assert source == c.turn and completed_action is None
                values = re.findall(
                    r"Beschikbare pakketten: (\d+)", "\n".join(self_context)
                )
                observations.append(values)
                return ConversationModelResult(
                    "<!-- stil -->" if hidden and len(observations) == 1
                    else f"Er ontbreken {100 - int(values[0])} pakketten.",
                    "controlled",
                    None,
                    usage=ConversationModelUsage.measured(
                        tool_calls=0, input_tokens=40, output_tokens=10
                    ),
                )

        runner = DelegatedDigitalRunner(
            c.svc.store,
            c.svc.digital_profile,
            source_loader=lambda source: c.turn,
            memory=Memory(),
            model=Model(),
            identity=IdentityProfile("Eva", "Behulpzaam", ("Wees eerlijk.",)),
            connector_tools=(),
            clock=lambda: c.clock[0],
        )
        outcome = asyncio.run(runner.run(work.spec, call_id=work.call_id))
        assert observations == [["92"]] * (2 if hidden else 1)
        assert outcome.status == "succeeded" and outcome.result is not None, outcome
        assert outcome.usage.tool_calls == 0
        assert outcome.result.output == "Er ontbreken 8 pakketten."
        c.svc.store.record_success(work, outcome.result, now=c.clock[0])
        result = c.svc.private_return(c.turn, "poll")["result"]
        assert (
            result["work_id"] == work.work_id
            and result["output"] == outcome.result.output
        )
        assert c.svc.private_return(c.turn, "poll")["result"] is None
        assert c.restart().run_once() == "idle"
        assert len(_runs(c.svc)) == len(c.calls) == 1


def test_reuse_needs_exact_target_in_same_private_conversation(
    database, tmp_path, monkeypatch
):
    with _case(database, tmp_path, monkeypatch, "reuse") as c:
        c.open_form()
        c.release.set()
        assert _settle(c.scheduler) == "dispatched"
        first = c.calls[0][0]
        c.page.value = 83
        for index, requested in enumerate((URL, URL + "/archive")):
            turn = replace(
                c.turn,
                message_id=f"new-read-{index}",
                text=f"Controleer opnieuw ‘{requested}’.",
            )
            c.journal.admit(turn)
            scheduler = c.restart()
            scheduler.schedule(
                turn,
                request_key=f"other-{index}",
                request={"task": TASK, "website_url": URL},
            )
            c.journal.commit_reply(
                turn,
                GroundedReply(
                    turn.conversation_id,
                    turn.message_id,
                    "Ik controleer de pagina.",
                    (),
                    turn.occurred_at,
                    "test",
                ),
            )
            assert _settle(scheduler) == "dispatched"
        assert len(c.calls) == 3 and c.calls[1] == (first, URL, False)
        assert c.calls[2][2] and c.calls[2][0] != first
        for path in tmp_path.glob("private/website-logins/*.reading"):
            assert CONTENT.encode() not in path.read_bytes()
            assert path.stat().st_mode & 0o077 == 0

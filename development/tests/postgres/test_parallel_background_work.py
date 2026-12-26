"""One real PostgreSQL service, independent concurrent claims and a targeted owner stop."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, UTC
import hashlib
from pathlib import Path
import signal

import pytest
from sqlalchemy.engine import Engine

from eva.adapters.subagents.tool_free_child import ToolFreeChildOutcome
from eva.application.conversation import ConversationTurn
from eva.bootstrap.delegated_work_commands import DelegatedWorkConversationCommands
from eva.bootstrap.delegated_work_service import DelegatedWorkServiceSettings, serve_delegated_work_service
from eva.contracts.delegated_work import DelegatedWorkResult, DelegatedWorkSpec, DelegatedWorkUsage
from tests.postgres.test_delegated_work_store import (
    _admit, _dsn_secret, _id, _release, _seed_authority, _spec, _store, _usage,
)
from tests.postgres.test_scheduled_failure_return import database as database

NOW = datetime(2026, 8, 26, 12, 2, tzinfo=UTC)
LANES = 6


class ControlledRunner:
    """Hold the first wave open so a sequential worker cannot pass by running fast."""

    def __init__(self) -> None:
        self.active: set[str] = set()
        self.calls: dict[str, str] = {}
        self.stopped: list[str] = []
        self.ready = asyncio.Event()
        self.replaced = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, spec: DelegatedWorkSpec, *, call_id: str,
                  cancellation_event: object | None = None) -> ToolFreeChildOutcome:
        assert isinstance(cancellation_event, asyncio.Event)
        assert spec.work_id not in self.calls and call_id not in self.calls.values()
        self.calls[spec.work_id] = call_id
        self.active.add(spec.work_id)
        assert len(self.active) <= LANES
        if len(self.calls) == LANES:
            self.ready.set()
        if len(self.calls) == LANES + 1:
            self.replaced.set()
        try:
            if len(self.calls) == 1:
                await asyncio.wait_for(cancellation_event.wait(), timeout=15)
                self.stopped.append(spec.work_id)
                return ToolFreeChildOutcome(
                    status="cancelled", result=None, usage=DelegatedWorkUsage.unmeasured(),
                    retryable=False, error_fingerprint=hashlib.sha256(b"owner stop").hexdigest(),
                )
            await asyncio.wait_for(self.release.wait(), timeout=15)
            assert not cancellation_event.is_set()
            output = f"Result for {spec.task}"
            usage = _usage()
            result = DelegatedWorkResult.model_validate(dict(
                contract="DelegatedWorkResult/v1", schema_version=1,
                work_id=spec.work_id, call_id=call_id, spec_sha256=spec.sha256,
                output=output, output_sha256=hashlib.sha256(output.encode()).hexdigest(),
                usage=usage.model_dump(mode="json"), completed_at="2026-08-26T12:02:00Z",
            ))
            return ToolFreeChildOutcome(
                status="succeeded", result=result, usage=usage, retryable=False, error_fingerprint=None,
            )
        finally:
            self.active.remove(spec.work_id)


def test_six_lanes_replace_only_stopped_task_and_never_repeat_work(
    database: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    label = "parallel-background"
    scope, episode, binding = _seed_authority(database, label)
    store = _store(database, scope)
    principal = _id(label, "principal")

    def listed():
        return store.list_owned(owner_principal_id=principal, principal_binding_id=binding)

    specs: dict[str, DelegatedWorkSpec] = {}
    for index in range(2 * LANES):
        template = _spec(label, scope, episode, binding, work_suffix=f"job-{index:02d}")
        spec = DelegatedWorkSpec.model_validate({**template.model_dump(mode="json"), "task": f"Report {index}"})
        specs[spec.work_id] = spec
    settings = DelegatedWorkServiceSettings(
        database_dsn_file=str(_dsn_secret(database, tmp_path / "test-dsn")),
        scope=scope, worker_id="parallel-test", concurrency=LANES, poll_interval_seconds=0.05,
    )
    runner = ControlledRunner()

    async def scenario() -> str:
        # Capture the service's own graceful shutdown callback without signalling pytest.
        loop = asyncio.get_running_loop()
        handlers: dict[int, Callable[[], None]] = {}
        monkeypatch.setattr(loop, "add_signal_handler", handlers.__setitem__)
        monkeypatch.setattr(loop, "remove_signal_handler", handlers.pop)

        first_poll = asyncio.Event()
        second_poll = asyncio.Event()
        idle_polls = 0

        def clock() -> datetime:
            # One release is configured. Each worker asks the clock once per
            # attempted claim while no job can yet be running.
            nonlocal idle_polls
            idle_polls += 1
            if idle_polls == 1:
                first_poll.set()
            elif idle_polls == 2:
                second_poll.set()
            return NOW

        def serve(*, once=False):
            return serve_delegated_work_service(
                runner, release=_release(next(iter(specs.values()))), settings=settings, clock=clock, once=once,
            )

        running = asyncio.create_task(serve())
        try:
            async with asyncio.timeout(20):
                await first_poll.wait()
                assert idle_polls == 1 and not listed()
                # The first DB lookup runs in a thread. Wait for its empty
                # result and the next polling turn before admitting work.
                await second_poll.wait()
                for item in specs.values():
                    _admit(store, item)
                await runner.ready.wait()
                first_wave = set(runner.active)
                assert len(first_wave) == len(runner.calls) == LANES
                rows = listed()
                assert {r.spec.work_id for r in rows if r.state == "call_started"} == first_wave
                assert sum(r.state == "admitted" for r in rows) == LANES
                # The owner can ask for current work while every lane is blocked.
                # No model or external transport participates in this foreground turn.
                chat = DelegatedWorkConversationCommands(
                    store, owner_principal_id=principal, principal_binding_id=binding, clock=lambda: NOW,
                )

                def ask(who, linked):
                    turn = ConversationTurn.private(
                        "tenant:" + label, "installation:" + label, str(who), f"dashboard:{linked}",
                        "dashboard:parallel-status", "Toon mijn onderzoeken", "2026-08-26T12:02:00Z",
                    )
                    return chat.handle(turn, principal_binding_id=linked)

                assert await asyncio.to_thread(ask, _id(label, "other"), binding) is None
                assert await asyncio.to_thread(ask, principal, _id(label, "stale")) is None
                reply = await asyncio.wait_for(asyncio.to_thread(ask, principal, binding), timeout=5)
                assert reply is not None
                assert all(reply.text.count(f"{key}: call_started") == 1 for key in first_wave)
                assert runner.active == first_wave and not runner.release.is_set()
                target = next(iter(runner.calls))
                stopping = await asyncio.to_thread(
                    store.request_stop, target, owner_principal_id=principal, principal_binding_id=binding, now=NOW,
                )
                assert stopping.state == "call_started" and stopping.stop_requested_at == NOW
                await runner.replaced.wait()
                assert runner.stopped == [target]
                assert runner.active & first_wave == first_wave - {target}
                assert len(runner.active) == LANES
                runner.release.set()
                while any(r.state in ("admitted", "call_started") for r in listed()):
                    if running.done():
                        await running
                        pytest.fail("worker service exited before draining the queue")
                    await asyncio.sleep(0.02)
        finally:
            runner.release.set()
            if not running.done():
                handlers[signal.SIGTERM]()
            assert await asyncio.wait_for(running, timeout=10) == "stopped"
        assert await serve(once=True) == "completed"
        assert set(runner.calls) == set(specs) and not runner.active
        return target

    stopped = asyncio.run(scenario())
    rows = listed()
    assert len(rows) == len(specs)
    for row in rows:
        key = row.spec.work_id
        assert row.call_id == runner.calls[key] and row.lease_owner is None
        if key == stopped:
            assert row.state == "stopped" and row.result is None and row.stop_requested_at == NOW
        else:
            assert row.state == "succeeded" and row.stop_requested_at is None
            assert row.result is not None and row.result.work_id == key
            assert row.result.output == f"Result for {specs[key].task}"
            assert row.result.call_id == runner.calls[key] and row.result.spec_sha256 == specs[key].sha256
            assert row.result.spec_sha256 == specs[key].sha256
            assert row.result.output == f"Result for {specs[key].task}"

"""Separate-process service loop for Eva's durable, bounded subagent work.

The service deliberately receives a closed runner from the release bootstrap.
Task text can therefore never select a model, provider, price or worker program.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import sys
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

# Existing appliance units can still invoke this module on their first upgrade.
# Plan/drain are child calls from Rust and must never start another supervisor.
if (__name__ == "__main__" and len(sys.argv) == 1
        and os.environ.get("EVA_DELEGATED_WORKER_ID") == "eva2-local-worker"
        and (Path(sys.prefix) / "lib/python3.12/site-packages/eva-runtime.sha256").is_file()):
    os.environ.setdefault("EVA_DELEGATED_WORK_HEALTH_HOST", "127.0.0.1")
    os.environ.setdefault("EVA_DELEGATED_WORK_HEALTH_PORT", "44718")
    worker = str(Path(sys.executable).with_name("eva-worker-rs"))
    os.execv(worker, [worker, "--python", sys.executable])

if __name__ == "__main__":
    from eva.application.task_runtime import require_runtime

    require_runtime()

_HEALTH_CACHE_FILE = Path("/tmp/eva-delegated-work-check.cache")
_HEALTH_CACHE_TTL_SECONDS = 120.0
_HEALTH_CACHE_REFRESH_SECONDS = 45.0

if (
    __name__ == "__main__"
    and sys.argv[1:] == ["--check"]
    and "PYTEST_CURRENT_TEST" not in os.environ
):
    try:
        _lease = os.environ.get("EVA_MODEL_ACCESS_LEASE_FILE", "").strip()
        _dsn = os.environ.get("EVA_DATABASE_DSN_FILE", "").strip()
        if (
            _lease
            and _dsn
            and not _HEALTH_CACHE_FILE.is_symlink()
            and _HEALTH_CACHE_FILE.is_file()
            and time.time() - _HEALTH_CACHE_FILE.stat().st_mtime < _HEALTH_CACHE_TTL_SECONDS
        ):
            _key = hashlib.sha256(
                Path(_lease).read_bytes() + b"\0" + Path(_dsn).read_bytes()
            ).hexdigest()
            if _HEALTH_CACHE_FILE.read_text(encoding="utf-8").strip() == _key:
                raise SystemExit(0)
    except OSError:
        pass

from eva.operations.restore_activation import require_restore_activation
import sqlalchemy as sa

from eva.adapters.postgres.delegated_work import (
    DelegatedWorkReleaseSelector,
    PostgresDelegatedWorkStore,
)
from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    external_timeline_scope,
)
from eva.adapters.credentials.runtime_files import read_runtime_secret_file
from eva.operations.delegated_work_worker import ChildRunner, DelegatedWorkWorker
from eva.bootstrap.worker_liveness import MAX_WORKER_LANES

# These revisions preserve existing work contracts. The newest revision adds
# proactive_feedback for Calm 5-Tier Escalation (#102); previous revisions remain compatible.
_SCHEMA_HEAD = "4e_0015_proactive_feedback"
_COMPATIBLE_SCHEMA_HEADS = frozenset({
    "4e_0010_memory_compaction",
    "4e_0011_timeline_type_time",
    "4e_0012_conversation_source_lock",
    "4e_0013_agentmail_drafts",
    "4e_0014_household_triggers",
    _SCHEMA_HEAD,
})


def _provider_release() -> DelegatedWorkReleaseSelector:
    from eva.adapters.subagents.tool_free_child import OUTPUT_SCHEMA_SHA256
    from eva.bootstrap.delegated_work_provider import (
        ENGINE_RELEASE_SHA256,
        MODEL_PROFILE_RELEASE_SHA256,
        WORKER_PROFILE_RELEASE_SHA256,
        WORKER_PROGRAM_SHA256,
    )

    return DelegatedWorkReleaseSelector(
        worker_profile_release_sha256=WORKER_PROFILE_RELEASE_SHA256,
        model_profile_release_sha256=MODEL_PROFILE_RELEASE_SHA256,
        worker_program_sha256=WORKER_PROGRAM_SHA256,
        engine_release_sha256=ENGINE_RELEASE_SHA256,
        output_schema_sha256=OUTPUT_SCHEMA_SHA256,
    )


@asynccontextmanager
async def _open_provider_runner(model_access_lease_file: Path):
    from eva.bootstrap.delegated_work_provider import open_delegated_work_runner

    async with open_delegated_work_runner(
        model_access_lease_file=model_access_lease_file
    ) as runner:
        yield runner


@dataclass(frozen=True, slots=True)
class DelegatedWorkServiceSettings:
    """Non-secret process settings plus one private DSN-file reference."""

    database_dsn_file: str
    scope: TimelineScope
    worker_id: str
    poll_interval_seconds: float = 0.25
    concurrency: int = 1
    health_port: int | None = None
    native_mode: Literal["plan", "drain"] | None = None

    def __post_init__(self) -> None:
        if self.health_port is not None and (type(self.health_port) is not int or not 1 <= self.health_port <= 65535):
            raise ValueError("delegated worker health port must be 1..65535")
        if not os.path.isabs(self.database_dsn_file):
            raise ValueError("delegated worker DSN file must be absolute")
        if not self.worker_id or len(self.worker_id) > 120:
            raise ValueError("delegated worker ID is invalid")
        if type(self.concurrency) is not int or not 1 <= self.concurrency <= MAX_WORKER_LANES:
            raise ValueError(f"delegated worker concurrency must be 1..{MAX_WORKER_LANES}")
        if not 0.05 <= self.poll_interval_seconds <= 5:
            raise ValueError("delegated worker poll interval must be 0.05..5 seconds")

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str] | None = None
    ) -> DelegatedWorkServiceSettings:
        values = os.environ if environment is None else environment
        if "EVA_DATABASE_DSN" in values:
            raise RuntimeError(
                "EVA_DATABASE_DSN is forbidden; use EVA_DATABASE_DSN_FILE"
            )

        def required(name: str) -> str:
            value = values.get(name, "").strip()
            if not value:
                raise RuntimeError(f"{name} is required")
            return value

        try:
            # Managed owner work is stored in the dashboard authority namespace.
            # Older standalone workers retain their normalized runtime namespace.
            storage_ids = (values.get("EVA_DASHBOARD_TENANT_ID", "").strip(),
                           values.get("EVA_DASHBOARD_INSTALLATION_ID", "").strip())
            if any(storage_ids):
                scope = TimelineScope(UUID(required("EVA_DASHBOARD_TENANT_ID")),
                                      UUID(required("EVA_DASHBOARD_INSTALLATION_ID")))
            else:
                scope = external_timeline_scope(
                    required("EVA_RUNTIME_TENANT_ID"),
                    required("EVA_RUNTIME_INSTALLATION_ID"),
                    "delegated worker scope is required",
                )
            interval = float(values.get("EVA_DELEGATED_WORK_POLL_SECONDS", "0.25"))
            concurrency = int(values.get("EVA_DELEGATED_WORK_CONCURRENCY", "1"))
            raw_health_port = values.get("EVA_DELEGATED_WORK_HEALTH_PORT", "").strip()
            health_port = int(raw_health_port) if raw_health_port else None
        except ValueError as error:
            raise RuntimeError("delegated worker process settings are invalid") from error
        return cls(
            database_dsn_file=required("EVA_DATABASE_DSN_FILE"),
            scope=scope,
            worker_id=required("EVA_DELEGATED_WORKER_ID"),
            poll_interval_seconds=interval,
            concurrency=concurrency,
            health_port=health_port,
        )


@dataclass(frozen=True, slots=True)
class OpenAIDelegatedWorkSettings:
    """Closed process settings; sensitive bytes remain in mounted files."""

    service: DelegatedWorkServiceSettings
    model_access_lease_file: Path
    research_enabled: bool = False
    digital_enabled: bool = False
    research_budget_file: Path | None = None
    research_tenant_id: str | None = None
    research_installation_id: str | None = None
    household_work_config_file: Path | None = None

    def __post_init__(self) -> None:
        if self.household_work_config_file is not None and (
                not self.household_work_config_file.is_absolute() or not self.research_enabled):
            raise ValueError("household work requires public research and an absolute configuration file")
        if type(self.digital_enabled) is not bool:
            raise ValueError("digital switch must be a boolean")
        if type(self.research_enabled) is not bool:
            raise ValueError("research switch must be a boolean")
        if self.research_enabled and (self.research_budget_file is None
                or not self.research_budget_file.is_absolute()
                or not self.research_tenant_id or not self.research_installation_id):
            raise ValueError("research requires an absolute budget file and runtime scope")
        if not self.model_access_lease_file.is_absolute():
            raise ValueError("delegated model lease file must be absolute")

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str] | None = None
    ) -> OpenAIDelegatedWorkSettings:
        values = os.environ if environment is None else environment
        forbidden = {
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "EVA_DELEGATED_MODEL",
            "EVA_DELEGATED_MODEL_ENDPOINT",
        }
        if forbidden & set(values):
            raise RuntimeError("inline delegated provider authority is forbidden")
        lease = values.get("EVA_MODEL_ACCESS_LEASE_FILE", "").strip()
        if not lease:
            raise RuntimeError("EVA_MODEL_ACCESS_LEASE_FILE is required")
        enabled = values.get("EVA_DELEGATED_RESEARCH_ENABLED", "false")
        if enabled not in {"true", "false"}:
            raise RuntimeError("EVA_DELEGATED_RESEARCH_ENABLED must be true or false")
        digital = values.get("EVA_DELEGATED_DIGITAL_ENABLED", "false")
        if digital not in {"true", "false"}:
            raise RuntimeError("EVA_DELEGATED_DIGITAL_ENABLED must be true or false")
        research = {}
        if enabled == "true":
            names = ("EVA_RUNTIME_RESOURCE_BUDGET_FILE", "EVA_RUNTIME_TENANT_ID", "EVA_RUNTIME_INSTALLATION_ID")
            if any(not values.get(name, "").strip() for name in names):
                raise RuntimeError("research budget file and runtime scope are required")
            research = dict(research_enabled=True,
                research_budget_file=Path(values[names[0]].strip()),
                research_tenant_id=values[names[1]].strip(),
                research_installation_id=values[names[2]].strip())
        return cls(
            **research,
            digital_enabled=digital == "true",
            household_work_config_file=(Path(values["EVA_HOUSEHOLD_WORK_CONFIG_FILE"])
                if values.get("EVA_HOUSEHOLD_WORK_CONFIG_FILE") else None),
            service=DelegatedWorkServiceSettings.from_environment(values),
            model_access_lease_file=Path(lease),
        )


def _research_composition(settings: OpenAIDelegatedWorkSettings):
    """Read only the same installed budget, bound to this worker's runtime scope."""
    from eva.adapters.credentials.runtime_files import read_private_runtime_file_bytes
    from eva.contracts.runtime_budget import RuntimeResourceBudget
    from eva.bootstrap.delegated_research import build_public_research_composition
    if not settings.research_enabled:
        raise RuntimeError("public research is not enabled")
    budget = RuntimeResourceBudget.from_bytes(
        read_private_runtime_file_bytes(str(settings.research_budget_file),
            setting_name="EVA_RUNTIME_RESOURCE_BUDGET_FILE"),
        expected_tenant_id=settings.research_tenant_id,
        expected_installation_id=settings.research_installation_id)
    return build_public_research_composition(model_access_lease_file=settings.model_access_lease_file,
        resource_budget=budget)


def _compute_health_cache_key(*, lease_file: str | Path, dsn_file: str | Path) -> str:
    lease_bytes = Path(lease_file).read_bytes()
    dsn_bytes = Path(dsn_file).read_bytes()
    return hashlib.sha256(lease_bytes + b"\0" + dsn_bytes).hexdigest()


def _write_health_cache_atomic(cache_file: Path, cache_key: str) -> None:
    if cache_file.is_symlink() or cache_file.parent.is_symlink():
        raise OSError("refusing symlinked health cache path")
    fd, tmp_name = tempfile.mkstemp(prefix=".eva-dw-health-", dir=str(cache_file.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(cache_key)
            handle.flush()
        os.replace(tmp_name, cache_file)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def _clear_health_cache(cache_file: Path = _HEALTH_CACHE_FILE) -> None:
    with suppress(OSError):
        if not cache_file.is_symlink():
            cache_file.unlink(missing_ok=True)


def _probe_live_worker_health(
    *,
    engine: sa.Engine,
    lease_file: Path,
    dsn_file: str | Path,
    cache_file: Path = _HEALTH_CACHE_FILE,
) -> bool:
    """Verify live model lease + schema head in-process and refresh atomic health cache."""
    from eva.bootstrap.delegated_work_provider import validate_delegated_model_access_lease

    try:
        validate_delegated_model_access_lease(lease_file)
        with engine.connect() as connection:
            revision = connection.scalar(
                sa.text("SELECT version_num FROM public.eva_alembic_version")
            )
            if revision not in _COMPATIBLE_SCHEMA_HEADS:
                raise RuntimeError("delegated worker schema head differs")
        key = _compute_health_cache_key(lease_file=lease_file, dsn_file=dsn_file)
        _write_health_cache_atomic(cache_file, key)
        return True
    except Exception:
        _clear_health_cache(cache_file)
        return False


class DelegatedWorkService:
    """Poll one PostgreSQL authority through a bounded set of worker lanes."""

    def __init__(
        self,
        worker: DelegatedWorkWorker,
        *,
        poll_interval_seconds: float,
        additional_workers: tuple[DelegatedWorkWorker, ...] = (),
        health_port: int | None = None,
        health_probe: Callable[[], bool] | None = None,
        health_refresh_seconds: float = _HEALTH_CACHE_REFRESH_SECONDS,
        drain_after: float | None = None,
        native_slots: tuple[tuple[DelegatedWorkWorker, ...], ...] = (),
        health_cache_cleanup: Callable[[], None] | None = None,
    ) -> None:
        if not 0.05 <= poll_interval_seconds <= 5:
            raise ValueError("delegated worker poll interval must be 0.05..5 seconds")
        workers = (worker, *additional_workers)
        if len(workers) > MAX_WORKER_LANES or len(set(map(id, workers))) != len(workers):
            raise ValueError(f"delegated service needs 1..{MAX_WORKER_LANES} distinct workers")
        if health_port is not None and (type(health_port) is not int or not 1 <= health_port <= 65535):
            raise ValueError("delegated worker health port must be 1..65535")
        if health_refresh_seconds <= 0:
            raise ValueError("delegated worker health refresh interval must be positive")
        if native_slots and (
                len(native_slots) != len(workers)
                or not 1 <= len(native_slots[0]) <= 4
                or any(len(row) != len(native_slots[0]) or row[0] is not workers[i]
                       for i, row in enumerate(native_slots))):
            raise ValueError("invalid native worker slots")
        self._native_slots = native_slots
        self._drain_after = drain_after
        self._health_port = health_port
        self._health_probe = health_probe
        self._health_refresh_seconds = health_refresh_seconds
        self._health_cache_cleanup = health_cache_cleanup
        self._worker = worker
        self._workers = workers
        self._poll_interval_seconds = poll_interval_seconds

    async def serve(self, *, once: bool = False) -> Literal["stopped", "completed"]:
        """Run in one OS process; SIGTERM/SIGINT reaches the active model call."""

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        installed: list[signal.Signals] = []
        try:
            for requested_signal in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(requested_signal, stop.set)
                installed.append(requested_signal)
        except (NotImplementedError, RuntimeError) as error:
            for installed_signal in installed:
                loop.remove_signal_handler(installed_signal)
            raise RuntimeError(
                "delegated worker requires process signal handling"
            ) from error
        # Only one lane looks for work while the queue is empty. A successful
        # claim passes the polling turn on immediately, before the model runs.
        from eva.application.task_runtime import engine as task_engine

        native = self._drain_after is not None and os.environ.get("EVA_NATIVE_WORK_SCHEDULER") == "1"
        polling = asyncio.Lock()
        multi = len(self._workers) > 1 and not once
        busy = 0
        idle_since = loop.time()
        idle_streak = 0
        delays = () if native else task_engine().worker_idle_delays(self._poll_interval_seconds, multi)

        async def lane(worker):
            nonlocal idle_streak, busy, idle_since
            owns_poll = False

            def claimed():
                nonlocal owns_poll, idle_streak, busy
                busy += 1
                idle_streak = 0
                owns_poll = False
                polling.release()

            try:
                while not stop.is_set():
                    if not multi:
                        disposition = await worker.run_once(cancellation_event=stop)
                    else:
                        await polling.acquire()
                        owns_poll = True
                        if stop.is_set():
                            return
                        disposition = await worker.run_once(cancellation_event=stop, on_claim=claimed)
                    if multi and not owns_poll:
                        busy -= 1
                        idle_since = loop.time()
                    elif disposition != "idle":
                        idle_since = loop.time()
                    elif (self._drain_after is not None and not busy
                          and loop.time() - idle_since >= self._drain_after):
                        # We own the only queue poll. No other lane can acquire
                        # a claim between the last idle check and the drain.
                        stop.set()
                        return
                    if once:
                        return
                    if disposition == "idle" and (owns_poll or not multi):
                        idle_streak = min(idle_streak + 1, len(delays) - 1)
                        wait_seconds = delays[idle_streak]
                        try:
                            await asyncio.wait_for(stop.wait(), timeout=wait_seconds)
                        except TimeoutError:
                            pass
                    elif not multi:
                        idle_streak = 0
                    if owns_poll:
                        owns_poll = False
                        polling.release()
            except BaseException:
                # Join every outstanding provider call on process shutdown.
                stop.set()
                raise
            finally:
                if owns_poll:
                    polling.release()

        # A v2 command can only index a sealed runner on the specified lane.
        # Neither work identifiers nor model or grant data cross this socket.
        turns = [asyncio.Event() for _ in self._workers] if native else []
        slots = self._native_slots
        selected: list[DelegatedWorkWorker | None] = [None] * len(turns)

        def receive_turn() -> None:
            try:
                command = os.read(0, 1)
            except BlockingIOError:
                return
            except OSError:
                command = b""
            if command:
                lane = command[0] & 7 if slots else command[0]
                profile = (command[0] - 0x40) >> 3 if slots else 0
                if lane < len(turns) and selected[lane] is None:
                    row = slots[lane] if slots else (self._workers[lane],)
                    if 0 <= profile < len(row):
                        selected[lane] = row[profile]
                        turns[lane].set()
                        return
            loop.remove_reader(0)
            stop.set()

        async def execute_turn(index):
            turn = turns[index]
            acquired = False

            def claimed():
                nonlocal acquired
                acquired = True
                os.write(0, bytes([0x10 + index]))

            try:
                while not stop.is_set():
                    await turn.wait()
                    turn.clear()
                    if stop.is_set():
                        return
                    acquired = False
                    worker = selected[index]
                    if worker is None:
                        raise RuntimeError("native turn missing")
                    await worker.run_once(cancellation_event=stop, on_claim=claimed)
                    selected[index] = None
                    os.write(0, bytes([(0x30 if acquired else 0x20) + index]))
            except BaseException:
                stop.set()
                raise

        workers = self._workers[:1] if once else self._workers
        tasks = [asyncio.create_task(execute_turn(index) if native else lane(worker))
                 for index, worker in enumerate(workers)]

        async def report_lanes() -> None:
            # stdin is a private socket inherited from the native parent.
            # Report actual liveness from the same event loop as the providers.
            try:
                os.set_blocking(0, False)
                if native:
                    loop.add_reader(0, receive_turn)
                while not stop.is_set():
                    count = sum(not task.done() for task in tasks)
                    pulse = 0x90 if slots else 0x80 if native else 0
                    os.write(0, bytes([pulse + count]))
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=0.5)
                    except TimeoutError:
                        pass
            except OSError:
                stop.set()
            finally:
                if native:
                    loop.remove_reader(0)
                    stop.set()
                    for turn in turns:
                        turn.set()

        heartbeat = asyncio.create_task(report_lanes()) if self._drain_after is not None else None

        async def maintain_health_cache() -> None:
            while not stop.is_set():
                if not tasks or any(t.done() for t in tasks):
                    if self._health_cache_cleanup is not None:
                        self._health_cache_cleanup()
                    return
                if self._health_probe is not None:
                    await asyncio.to_thread(self._health_probe)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self._health_refresh_seconds)
                except TimeoutError:
                    pass

        health_task = (
            asyncio.create_task(maintain_health_cache())
            if (not once and self._health_probe is not None)
            else None
        )
        group = asyncio.gather(*tasks)
        try:
            try:
                if self._health_port is None:
                    await asyncio.shield(group)
                else:
                    from eva.bootstrap.worker_liveness import worker_liveness
                    host = os.environ.get("EVA_DELEGATED_WORK_HEALTH_HOST", "0.0.0.0")
                    if host not in {"127.0.0.1", "0.0.0.0"}:
                        raise ValueError("invalid delegated worker health host")
                    async with worker_liveness(port=self._health_port, stop=stop, lanes=tuple(tasks), host=host):
                        await asyncio.shield(group)
            except BaseException:
                stop.set()
                # Join every lane before disposing the shared engine/provider.
                await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
                raise
            return "stopped" if stop.is_set() else "completed"
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
            if health_task is not None:
                health_task.cancel()
                with suppress(asyncio.CancelledError):
                    await health_task
            if self._health_cache_cleanup is not None:
                self._health_cache_cleanup()
            for requested_signal in installed:
                loop.remove_signal_handler(requested_signal)


def run_delegated_work_service(
    runner: ChildRunner,
    *,
    release: DelegatedWorkReleaseSelector,
    settings: DelegatedWorkServiceSettings | None = None,
    once: bool = False,
    clock: Callable[[], datetime] | None = None,
) -> Literal["stopped", "completed"]:
    """Construct the scoped store without exposing DSN or profiles in argv/logs."""

    return asyncio.run(
        serve_delegated_work_service(
            runner,
            release=release,
            settings=settings,
            once=once,
            clock=clock,
        )
    )


async def serve_delegated_work_service(
    runner: ChildRunner,
    *,
    release: DelegatedWorkReleaseSelector,
    settings: DelegatedWorkServiceSettings | None = None,
    once: bool = False,
    clock: Callable[[], datetime] | None = None,
    digital_settings=None,
) -> Literal["stopped", "completed"]:
    """Run the service inside an existing async provider lifecycle."""

    selected = settings or DelegatedWorkServiceSettings.from_environment()
    database_dsn = read_runtime_secret_file(
        selected.database_dsn_file,
        setting_name="EVA_DATABASE_DSN_FILE",
    )
    engine = sa.create_engine(
        sqlalchemy_postgres_dsn(database_dsn),
        pool_pre_ping=True,
        connect_args={
            "prepare_threshold": None,
            "options": "-c plan_cache_mode=force_custom_plan",
        },
    )
    try:
        require_restore_activation(engine)
        workers = []
        native_slots = []
        selective = (selected.native_mode == "drain" and not once
                     and os.environ.get("EVA_NATIVE_WORK_SCHEDULER") == "1"
                     and os.environ.get("EVA_NATIVE_WORK_SELECTOR") == "2")
        lane_count = 1 if once else selected.concurrency
        for index in range(lane_count):
            store = PostgresDelegatedWorkStore(engine, selected.scope,
                household_authorizer=getattr(runner, "household_authorizer", None))
            bound_runner = runner.bind_store(store) if callable(getattr(runner, "bind_store", None)) else runner
            lane_release = release
            if digital_settings is not None:
                from eva.bootstrap.delegated_digital_composition import (
                    build_digital_runner, DigitalEnabledDelegatedRunner)
                expected_scope = TimelineScope(UUID(digital_settings.dashboard_tenant_id),
                                               UUID(digital_settings.dashboard_installation_id))
                if expected_scope != store.scope:
                    raise ValueError("digital worker storage scope differs")
                # Connector and model objects belong to a lane; task counters
                # and journals continue to be created by the existing runner.
                digital_runner = build_digital_runner(digital_settings, store,
                    household_authority=getattr(runner, "household_authority", None))
                bound_runner = DigitalEnabledDelegatedRunner(bound_runner, digital_runner)
                lane_release = (release if isinstance(release, tuple) else (release,)) + (digital_runner.profile.release,)
            releases = lane_release if isinstance(lane_release, tuple) else (lane_release,)
            if selected.native_mode is not None:
                # A changed release can only wake a newly validated generation.
                # Compare every composed slot before any lane can claim work.
                import json
                plan = {
                    "tenant": str(selected.scope.tenant_id),
                    "installation": str(selected.scope.installation_id),
                    "lanes": lane_count,
                    "interval": selected.poll_interval_seconds,
                    "port": selected.health_port,
                    "profiles": [asdict(item) for item in releases],
                }
                if selected.native_mode == "plan":
                    print(json.dumps(plan))
                    return "completed"
                if json.loads(os.environ["EVA_NATIVE_WORK_PLAN"]) != plan:
                    raise SystemExit(75)
            worker_id = (selected.worker_id if lane_count == 1 else
                         f"{selected.worker_id[:112]}:slot-{index + 1}")
            # One runner and store per lane. Only the lightweight release
            # selectors differ. A single lane never runs two concurrently.
            choices = releases if selective else (lane_release,)
            row = tuple(DelegatedWorkWorker(
                store, bound_runner, worker_id=worker_id, release=choice,
                clock=clock or (lambda: datetime.now(UTC).replace(microsecond=0)),
            ) for choice in choices)
            workers.append(row[0])
            if selective:
                native_slots.append(row)
        lease_env = os.environ.get("EVA_MODEL_ACCESS_LEASE_FILE", "").strip()
        enable_live_probe = bool(
            not once and "PYTEST_CURRENT_TEST" not in os.environ and lease_env
        )
        service = DelegatedWorkService(
            workers[0],
            additional_workers=tuple(workers[1:]),
            native_slots=tuple(native_slots),
            poll_interval_seconds=selected.poll_interval_seconds,
            health_port=None if selected.native_mode == "drain" else selected.health_port,
            drain_after=15.0 if selected.native_mode == "drain" else None,
            health_probe=(
                (lambda: _probe_live_worker_health(
                    engine=engine,
                    lease_file=Path(lease_env),
                    dsn_file=selected.database_dsn_file,
                ))
                if enable_live_probe
                else None
            ),
            health_cache_cleanup=(_clear_health_cache if enable_live_probe else None),
        )
        return await service.serve(once=once)
    finally:
        engine.dispose()


async def serve_openai_delegated_work(
    settings: OpenAIDelegatedWorkSettings,
    *,
    once: bool = False,
) -> Literal["stopped", "completed"]:
    """Run bounded worker lanes; each task opens its own provider session."""

    from eva.bootstrap.digital_worker_settings import digital_worker_settings
    digital_settings = await digital_worker_settings() if settings.digital_enabled else None
    if digital_settings is not None and not digital_settings.delegated_digital_enabled:
        raise ValueError("digital worker and runtime settings differ")
    if settings.research_enabled:
        from eva.bootstrap.delegated_research import serve_research_enabled_work
        research, profile = _research_composition(settings)
        authority = None
        if settings.household_work_config_file is not None:
            from eva.bootstrap.household_work_composition import load_household_work_authority
            authority = load_household_work_authority(settings.household_work_config_file,
                scope=settings.service.scope, profile=profile,
                model_lease_file=settings.model_access_lease_file)
        return await serve_research_enabled_work(settings, research, profile, once=once,
                                                household_authority=authority, digital_settings=digital_settings)

    async with _open_provider_runner(settings.model_access_lease_file) as runner:
        return await serve_delegated_work_service(
            runner,
            release=_provider_release(),
            digital_settings=digital_settings,
            settings=settings.service,
            once=once,
        )


def check_openai_delegated_work(
    settings: OpenAIDelegatedWorkSettings | None = None,
) -> None:
    """Check the sealed sidecar inputs without starting a provider request."""

    selected = settings or OpenAIDelegatedWorkSettings.from_environment()
    cache_file = _HEALTH_CACHE_FILE
    use_cache = settings is None and "PYTEST_CURRENT_TEST" not in os.environ
    cache_key = ""
    if use_cache:
        try:
            cache_key = _compute_health_cache_key(
                lease_file=selected.model_access_lease_file,
                dsn_file=selected.service.database_dsn_file,
            )
            if (
                not cache_file.is_symlink()
                and cache_file.is_file()
                and time.time() - cache_file.stat().st_mtime < _HEALTH_CACHE_TTL_SECONDS
                and cache_file.read_text(encoding="utf-8").strip() == cache_key
            ):
                return
        except OSError:
            pass

    from eva.bootstrap.delegated_work_provider import (
        validate_delegated_model_access_lease,
        verify_delegated_provider_dependencies,
    )

    verify_delegated_provider_dependencies()
    validate_delegated_model_access_lease(selected.model_access_lease_file)
    household_authority = None
    if selected.research_enabled:
        _, profile = _research_composition(selected)
        if selected.household_work_config_file is not None:
            from eva.bootstrap.household_work_composition import load_household_work_authority
            household_authority = load_household_work_authority(selected.household_work_config_file,
                scope=selected.service.scope, profile=profile,
                model_lease_file=selected.model_access_lease_file)
    database_dsn = read_runtime_secret_file(
        selected.service.database_dsn_file,
        setting_name="EVA_DATABASE_DSN_FILE",
    )
    engine = sa.create_engine(
        sqlalchemy_postgres_dsn(database_dsn),
        pool_pre_ping=True,
        connect_args={
            "prepare_threshold": None,
            "options": "-c plan_cache_mode=force_custom_plan",
        },
    )
    try:
        if selected.digital_enabled:
            from eva.bootstrap.runtime_settings import RuntimeSettings
            from eva.bootstrap.delegated_digital_composition import build_digital_runner
            runtime_settings = RuntimeSettings.from_environment()
            if (not runtime_settings.delegated_digital_enabled or
                    TimelineScope(UUID(runtime_settings.dashboard_tenant_id),
                                  UUID(runtime_settings.dashboard_installation_id)) != selected.service.scope):
                raise ValueError("digital worker runtime scope differs")
            digital = build_digital_runner(runtime_settings,
                PostgresDelegatedWorkStore(engine, selected.service.scope), household_authority=household_authority)
            digital.profile.release  # Validate exact source pins without a model request.
        with engine.connect() as connection:
            revision = connection.scalar(
                sa.text("SELECT version_num FROM public.eva_alembic_version")
            )
            if revision not in _COMPATIBLE_SCHEMA_HEADS:
                raise RuntimeError("delegated worker schema head differs")
        if use_cache and cache_key:
            with suppress(OSError):
                _write_health_cache_atomic(cache_file, cache_key)
    finally:
        engine.dispose()


def main(arguments: list[str] | None = None) -> int:
    """Run until SIGTERM/SIGINT; configuration failures return non-zero."""

    selected_arguments = sys.argv[1:] if arguments is None else arguments
    if selected_arguments == ["--check"]:
        check_openai_delegated_work()
        return 0
    if selected_arguments not in ([], ["--native-plan"], ["--native-drain"]):
        raise RuntimeError("delegated worker arguments are invalid")
    settings = OpenAIDelegatedWorkSettings.from_environment()
    if selected_arguments:
        mode = "plan" if selected_arguments == ["--native-plan"] else "drain"
        settings = replace(settings, service=replace(settings.service, native_mode=mode))
    asyncio.run(serve_openai_delegated_work(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DelegatedWorkService",
    "DelegatedWorkServiceSettings",
    "OpenAIDelegatedWorkSettings",
    "check_openai_delegated_work",
    "run_delegated_work_service",
    "serve_delegated_work_service",
    "serve_openai_delegated_work",
]

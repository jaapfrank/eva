"""Disposable PostgreSQL integration test. No Eva config, DNS, providers or prompts."""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

IMAGE = "pgvector/pgvector:0.8.5-pg18-trixie"


def check(command, **kwargs):
    return subprocess.check_output(command, text=True, timeout=30, **kwargs).strip()


def wait_for(predicate, seconds=12):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        try:
            if value := predicate():
                return value
        except (ConnectionError, http.client.HTTPException):
            pass
        time.sleep(0.05)
    raise AssertionError("timed out waiting for fixture state")


async def fixture():
    """Use the real six-lane service with no provider or authority."""
    from typing import cast

    from eva.bootstrap.delegated_work_service import DelegatedWorkService
    from eva.operations.delegated_work_worker import DelegatedWorkWorker

    root = Path.cwd()
    markers = tuple(root / f"claim-{i}" for i in range(6))
    with (root / "starts").open("a") as stream:
        print(os.getpid(), file=stream)

    class Lane:
        def __init__(self, slot):
            self.slot = slot

        async def run_once(self, *, cancellation_event, on_claim):
            with (root / "attempts").open("a") as stream:
                print(self.slot, file=stream)
            marker = next((path for path in markers if path.exists()), None)
            if marker is None:
                return "idle"
            marker.unlink()
            on_claim()
            (root / ("busy-" + marker.name)).touch()
            while not (root / "release").exists() and not cancellation_event.is_set():
                await asyncio.sleep(.025)
            outcome = "cancelled-" if cancellation_event.is_set() else "complete-"
            (root / (outcome + marker.name)).touch()
            return "succeeded"

    count = len(json.loads(os.environ["EVA_NATIVE_WORK_PLAN"])["profiles"])
    rows = tuple(tuple(cast(DelegatedWorkWorker, Lane(i)) for i in range(count)) for _ in range(6))
    lanes = [row[0] for row in rows]
    await DelegatedWorkService(lanes[0], additional_workers=tuple(lanes[1:]),
                               native_slots=rows if os.getenv("EVA_NATIVE_WORK_SELECTOR") == "2" else (),
                               poll_interval_seconds=.05, drain_after=15.0).serve()


def verify(binary, container, root, password):
    import psycopg
    from psycopg.types.json import Jsonb
    pg_port = check(["docker", "port", container, "5432/tcp"]).split(":")[-1]
    dsn = f"postgresql://postgres:{password}@127.0.0.1:{pg_port}/postgres"
    dsn_file = root / "dsn"
    dsn_file.write_text(dsn)
    dsn_file.chmod(0o600)
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    tenant = str(uuid4())
    installation = str(uuid4())
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "EVA_DATABASE_DSN_FILE": str(dsn_file),
        "EVA_MODEL_ACCESS_LEASE_FILE": str(root / "no-provider"),
        "EVA_DASHBOARD_TENANT_ID": tenant,
        "EVA_DASHBOARD_INSTALLATION_ID": installation,
        "EVA_DELEGATED_WORK_HEALTH_HOST": "127.0.0.1",
        "EVA_DELEGATED_WORK_HEALTH_PORT": str(port),
        "EVA_DELEGATED_WORK_CONCURRENCY": "6",
        "EVA_DELEGATED_WORK_POLL_SECONDS": "0.05",
        "EVA_DELEGATED_WORKER_ID": "fixture",
    }
    # The executable exercises the production plan and only substitutes
    # synthetic lanes for the provider-bearing drain invocation.
    runner = root / "python"
    runner.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(Path(__file__).resolve())!r},run_name='__main__')\n")
    runner.chmod(0o700)
    cmd = [binary, "--python", runner]

    def phase(expected):
        with_connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            with_connection.request("GET", "/health")
            response = with_connection.getresponse()
            result = json.loads(response.read())
            if response.getheader("X-Eva-Worker-Phase") != expected:
                return False
            ok = expected != "attention"
            assert response.status == (200 if ok else 503)
            assert result == {"contract": "EvaWorkerLiveness/v1",
                              "active_lanes": 6 if ok else 0,
                              "state": "ready" if ok else "attention"}
            return True
        finally:
            with_connection.close()

    def connect():
        try:
            return psycopg.connect(dsn, autocommit=True, connect_timeout=2)
        except psycopg.OperationalError:
            return None

    with wait_for(connect) as db:
        db.execute("""
            CREATE ROLE eva_runtime;
            CREATE SCHEMA eva_core;
            CREATE TABLE eva_core.restore_activation(held boolean, release_authority_sha256 text,
                target_database_oid oid);
            CREATE TABLE eva_core.delegated_work_runs(tenant_id uuid, installation_id uuid,
                state text, lease_owner text, lease_expires_at timestamptz, spec_payload jsonb);
            GRANT USAGE ON SCHEMA eva_core TO eva_runtime;
            GRANT SELECT ON eva_core.delegated_work_runs TO eva_runtime;
            ALTER TABLE eva_core.delegated_work_runs ENABLE ROW LEVEL SECURITY;
            CREATE POLICY p ON eva_core.delegated_work_runs USING (
                tenant_id = current_setting('eva.tenant_id')::uuid AND
                installation_id = current_setting('eva.installation_id')::uuid);
        """)
        plan = json.loads(check([sys.executable, "-m", "eva.bootstrap.delegated_work_service",
                                    "--native-plan"], env=env, cwd=root))
        release = plan["profiles"][0]
        insert = "INSERT INTO eva_core.delegated_work_runs VALUES (%s, %s, %s, %s, %s, %s)"
        for field in release:
            db.execute(insert, (tenant, installation, "admitted", None, None,
                                Jsonb(release | {field: "0" * 64})))
        for t, i, state in ((str(uuid4()), installation, "admitted"),
                            (tenant, str(uuid4()), "admitted"),
                            (tenant, installation, "call_started")):
            db.execute(insert, (t, i, state, None, None, Jsonb(release)))
        db.execute(insert, (tenant, installation, "admitted", "locked", "infinity", Jsonb(release)))
        check(cmd + ["--check"], env=env, cwd=root)
        assert check([binary, "--version"]) == "eva-worker-rs dispatch/2"
        (root / "plans").unlink()
        with subprocess.Popen(cmd, env=env, cwd=root) as worker:
            try:
                wait_for(lambda: phase("standby"))
                time.sleep(.4)
                assert not (root / "starts").exists()
                assert len((root / "plans").read_text().splitlines()) == 1
                rollup = Path(f"/proc/{worker.pid}/smaps_rollup").read_text()
                print("standby", next(x for x in rollup.splitlines() if x.startswith("Pss:")))
                (root / "claim-0").touch()
                for i in range(1, 6):
                    (root / f"claim-{i}").touch()
                db.execute("UPDATE eva_core.delegated_work_runs SET lease_expires_at='yesterday' WHERE lease_owner='locked'")
                wait_for(lambda: len(list(root.glob("busy-*"))) == 6 and phase("executing"))
                db.execute("DELETE FROM eva_core.delegated_work_runs")
                time.sleep(.75)
                assert phase("executing") and not list(root.glob("cancelled-*"))
                child = int((root / "starts").read_text())
                os.kill(child, signal.SIGSTOP)
                try:
                    wait_for(lambda: phase("attention"))
                finally:
                    os.kill(child, signal.SIGCONT)
                wait_for(lambda: phase("executing"))
                (root / "observed").unlink(missing_ok=True)
                assert (root / "attempts").read_text().splitlines() == ["0"] * 6
                release_at = time.monotonic()
                (root / "release").touch()
                wait_for(lambda: len(list(root.glob("complete-*"))) == 6 and phase("standby"))
                print("six lanes to standby, seconds", round(time.monotonic() - release_at, 2))
                empty_attempts = len((root / "attempts").read_text().splitlines()) - 6
                print("Python lane invocations after the queue emptied", empty_attempts)
                assert empty_attempts == 0
                # Empty queue must not compose another provider generation.
                assert not (root / "observed").exists()
                assert len((root / "starts").read_text().splitlines()) == 1
                (root / "release").unlink()
                for file in [*root.glob("busy-*"), *root.glob("complete-*")]:
                    file.unlink()
                (root / "claim-0").touch()
                rotated = release | {"worker_program_sha256": "a" * 64}
                # A row arrives before the catalog changes. After one
                # complete old-plan recheck, rotate only the catalog.
                (root / "observed").unlink(missing_ok=True)
                db.execute(insert, (tenant, installation, "admitted", None, None, Jsonb(rotated)))
                wait_for(lambda: (root / "observed").exists() and phase("standby"))
                time.sleep(.15)
                assert not (root / "busy-claim-0").exists()
                profiles = [release] + [release | {"worker_program_sha256": c * 64} for c in "bc"] + [rotated]
                (root / "rotated").write_text(json.dumps(plan | {"profiles": profiles}))
                wait_for(lambda: (root / "busy-claim-0").exists() and phase("executing"), seconds=16)
                # Only release slot 3 matches. A single busy lane remains
                # active even with a fully empty database for the other five.
                assert (root / "attempts").read_text().splitlines()[6] == "3"
                db.execute("DELETE FROM eva_core.delegated_work_runs")
                time.sleep(2.35)
                assert phase("executing") and not list(root.glob("cancelled-*"))
                attempts = (root / "attempts").read_text().splitlines()
                assert set(attempts[6:]) == {"3"}
                # Drop the *read-only hint* session only in this disposable
                # fixture. Do not lose or re-run the existing provider call.
                terminated = db.execute("""
                    SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                    WHERE application_name = 'eva-worker-rs' AND datname = current_database()
                """).fetchall()
                assert terminated == [(True,)]
                wait_for(lambda: phase("attention"))
                (root / "claim-1").touch()
                db.execute(insert, (tenant, installation, "admitted", None, None, Jsonb(rotated)))
                time.sleep(2.35)
                assert phase("attention") and worker.poll() is None
                assert not list(root.glob("cancelled-*"))
                assert not (root / "busy-claim-1").exists()
                assert (root / "attempts").read_text().splitlines() == attempts
                db.execute("DELETE FROM eva_core.delegated_work_runs")
                (root / "release").touch()
                wait_for(lambda: (root / "complete-claim-0").exists() and phase("standby"))
                assert len((root / "starts").read_text().splitlines()) == 2
                assert not list(root.glob("cancelled-*"))
                assert (root / "attempts").read_text().splitlines() == attempts
                print("hint disconnected: no new claim, active call finished, standby reconnected")
                (root / "release").unlink()
                db.execute(insert, (tenant, installation, "admitted", None, None, Jsonb(rotated)))
                wait_for(lambda: (root / "busy-claim-1").exists() and phase("executing"))
                worker.terminate()
                assert worker.wait(timeout=8) == 0
                assert (root / "cancelled-claim-1").exists()
            finally:
                if worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=8)
        # Run the real CLI against a fresh empty queue with its production
        # columns. Suppress the host-shared /tmp health cache in this test.
        from sqlalchemy.dialects import postgresql
        from sqlalchemy.schema import CreateTable

        from eva.adapters.postgres.current_catalog import delegated_work_runs
        db.execute("DROP TABLE eva_core.delegated_work_runs")
        from typing import LiteralString, cast
        db.execute(cast(LiteralString, str(CreateTable(delegated_work_runs, include_foreign_key_constraints=[]).compile(
            dialect=postgresql.dialect()))))
        db.execute("GRANT SELECT, UPDATE ON eva_core.delegated_work_runs TO eva_runtime")
        mismatch = subprocess.run(
            [sys.executable, "-m", "eva.bootstrap.delegated_work_service", "--native-drain"],
            cwd=root, env=env | {"PYTEST_CURRENT_TEST": "isolated",
                                 "EVA_NATIVE_WORK_PLAN": (root / "rotated").read_text()},
            capture_output=True, check=False, timeout=10)
        assert mismatch.returncode == 75
        parent, child = socket.socketpair()
        with parent, child, subprocess.Popen([sys.executable, "-m", "eva.bootstrap.delegated_work_service",
                                   "--native-drain"], stdin=child.fileno(), cwd=root,
                                  env=env | {"PYTEST_CURRENT_TEST": "isolated", "EVA_NATIVE_WORK_PLAN": json.dumps(plan)}) as drain:
            try:
                parent.settimeout(8)
                assert parent.recv(1) == bytes([6])
                assert drain.wait(timeout=20) == 0
            finally:
                if drain.poll() is None:
                    drain.terminate()
                    drain.wait(timeout=8)
        # Repeat on the versioned socket with a real, scoped store. The
        # executor may poll only the requested lane and must report it empty.
        for extra, pulse, command in (({}, 0x86, 0), ({"EVA_NATIVE_WORK_SELECTOR": "2"}, 0x96, 0x40)):
            parent, child = socket.socketpair()
            with parent, child, subprocess.Popen(
                [sys.executable, "-m", "eva.bootstrap.delegated_work_service", "--native-drain"],
                stdin=child.fileno(), cwd=root,
                env=env | extra | {"PYTEST_CURRENT_TEST": "isolated", "EVA_NATIVE_WORK_SCHEDULER": "1",
                           "EVA_NATIVE_WORK_PLAN": json.dumps(plan)},
            ) as drain:
                try:
                    parent.settimeout(8)
                    assert parent.recv(1) == bytes([pulse])
                    for lane in (5, 0, 3):
                        parent.sendall(bytes([command + lane]))
                        for _ in range(16):
                            status = parent.recv(1)
                            if status != bytes([pulse]):
                                break
                        assert status == bytes([0x20 + lane])
                    parent.sendall(bytes([0xFF]))
                    assert drain.wait(timeout=8) == 0
                finally:
                    if drain.poll() is None:
                        drain.terminate()
                        drain.wait(timeout=8)
        db.execute("INSERT INTO eva_core.restore_activation VALUES (true, NULL, 0)")
        assert subprocess.run(cmd + ["--check"], cwd=root, env=env,
                              capture_output=True, check=False, timeout=15).returncode != 0
        assert len((root / "starts").read_text().splitlines()) == 3


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "-m":
        if sys.argv[-1] == "--native-plan":
            with Path("plans").open("a") as stream:
                print(os.getpid(), file=stream)
            if Path("rotated").exists():
                print(Path("rotated").read_text())
                return
            from eva.bootstrap.delegated_work_service import main as service
            result = service(["--native-plan"])
            Path("observed").touch()
            return result
        assert sys.argv[-1] == "--native-drain"
        asyncio.run(fixture())
        return
    binary = Path(sys.argv[1]).resolve(strict=True)
    password = secrets.token_hex(24)
    container = check(["docker", "run", "--pull=never", "--rm", "-d", "-p", "127.0.0.1::5432",
                       "-e", "POSTGRES_PASSWORD", IMAGE],
                      env=dict(os.environ, POSTGRES_PASSWORD=password))
    try:
        with tempfile.TemporaryDirectory() as root:
            verify(binary, container, Path(root), password)
    finally:
        check(["docker", "stop", "-t", "3", container])
    print("ok: isolated role, release, lease, health, drain, stop and restore hold")


if __name__ == "__main__":
    main()

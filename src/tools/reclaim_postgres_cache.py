"""One bounded cgroup-v2 cache reclaim for the local Eva database. Dry run by default."""
import argparse
import errno
import os
from pathlib import Path
import re
import subprocess

_MIB = 1024 * 1024
_TRIGGER_MIB = 2550
_SYSTEM = Path("/sys/fs/cgroup/system.slice")
_PROC = Path("/proc")
_UNITS = ("eva2-local-core", "eva2-local-worker", "eva2-appliance-wizard")
_INSPECT = ('{{.Id}} {{.Name}} {{.State.Health.Status}} '
            '{{index .Config.Labels "com.docker.compose.project"}} '
            '{{index .Config.Labels "com.docker.compose.service"}} {{.State.Pid}}')
_IDLE_QUERY = """
SELECT NOT (
    EXISTS (SELECT FROM pg_stat_activity WHERE backend_type='client backend'
            AND pid<>pg_backend_pid() AND state IS DISTINCT FROM 'idle')
 OR EXISTS (SELECT FROM pg_locks WHERE locktype='advisory')
 OR EXISTS (SELECT FROM eva_core.ingress_requests WHERE claim_expires_at>now()
            OR (admitted_deadline>now() AND decided_at IS NULL))
 OR EXISTS (SELECT FROM eva_core.delegated_work_runs WHERE lease_expires_at>now()
            OR state NOT IN ('needs_help','succeeded','verified','failed','stopped','ambiguous'))
 OR EXISTS (SELECT FROM eva_core.operational_checkpoints WHERE status NOT IN ('completed','cancelled')
            AND phase != 'memory_storage_retained' AND (
                updated_at>now()-interval '3 minutes'
                OR (phase='scheduled' AND (status!='active' OR deadline IS NULL
                    OR deadline<=now()+interval '3 minutes'))
                OR (deadline>now() AND phase NOT IN ('memory_storage_reserved','scheduled'))
                OR phase IN ('memory_retaining','memory_dream_dispatched','memory_storage_removing')))
 OR EXISTS (SELECT FROM eva_core.conversations WHERE updated_at>now()-interval '3 minutes')
);
"""
_IDLE = "BEGIN READ ONLY; SET LOCAL statement_timeout = '4s';" + _IDLE_QUERY + "ROLLBACK;"


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=10).strip()


def _container(service: str) -> tuple[str, Path]:
    row = docker("inspect", "--type", "container", "--format", _INSPECT, f"eva2-local-{service}")
    match = re.fullmatch(rf"([0-9a-f]{{64}}) /eva2-local-{service} healthy eva2-local {service} ([1-9][0-9]*)", row)
    if not match:
        raise RuntimeError("local container identity or health differs")
    cid, pid = match.groups()
    path = f"/system.slice/docker-{cid}.scope"
    if (_PROC / pid / "cgroup").read_text().strip() != "0::" + path:
        raise RuntimeError("container is not in the expected local systemd scope")
    return cid, _SYSTEM / f"docker-{cid}.scope"


def target() -> tuple[str, Path]:
    return _container("postgres")


def _rss(scope: Path, comm: str | None = None) -> int:
    pids = (scope / "cgroup.procs").read_text().split()
    if not pids or not all(pid.isdecimal() for pid in pids):
        raise RuntimeError("unit not ready")
    if comm:
        pids = [pid for pid in pids if (_PROC / pid / "comm").read_text().strip() == comm]
    if comm and len(pids) != 1:
        raise RuntimeError("expected one Hindsight API process")
    if len(set(pids)) != len(pids):
        raise RuntimeError("duplicate service process")
    total = 0
    parents = {}
    for pid in pids:
        proc = _PROC / pid
        if (proc / "cgroup").read_text().strip() != "0::/system.slice/" + scope.name:
            raise RuntimeError("process changed group")
        status = (proc / "status").read_text()
        line = re.search(r"^VmRSS:\s+([0-9]+) kB$", status, re.M)
        if not line:
            raise RuntimeError("process memory unavailable")
        total += int(line[1]) * 1024
        if len(pids) > 1:
            parent = re.search(r"^PPid:\s+([0-9]+)$", status, re.M)
            if not parent:
                raise RuntimeError("unknown service parent")
            parents[pid] = parent[1]
    if parents:
        roots = [pid for pid in pids if parents[pid] == "1"]
        if len(roots) != 1 or any(parents[pid] != roots[0] for pid in pids if pid != roots[0]):
            raise RuntimeError("unexpected service process tree")
        if (scope.name == "eva2-local-worker.service"
                and (_PROC / roots[0] / "comm").read_text().strip() == "eva-worker-rs"):
            raise BlockingIOError("worker executor busy")
        if scope.name != "eva2-appliance-wizard.service":
            raise RuntimeError("unexpected service helper")
        children = [pid for pid in pids if pid != roots[0]]
        python_busy = False
        for pid in children:
            proc = _PROC / pid
            try:
                name = (proc / "comm").read_text().strip()
                if name == "codex":
                    continue
                # A temporary interpreter child is active work, even while sleeping.
                # Check every sibling before deferring so an unknown child still fails.
                if re.fullmatch(r"python(?:3(?:\.\d+)?)?", name) and (proc / "exe").samefile(
                    _PROC / roots[0] / "exe"
                ):
                    python_busy = True
                    continue
            except FileNotFoundError as exc:
                if pid not in (scope / "cgroup.procs").read_text().split():
                    raise BlockingIOError("wizard helper exited") from exc
                raise
            raise RuntimeError("unexpected wizard helper")
        if python_busy:
            raise BlockingIOError("wizard interpreter busy")
        # Overlapping model calls are busy even when all threads wait on I/O.
        if len(children) > 1:
            raise BlockingIOError("parallel wizard helpers")
        child = children[0]
        # The main thread can sleep while another thread is doing work.
        tasks = _PROC / child / "task"
        threads = set(tasks.iterdir())
        if not threads or not all(re.search(r"^State:\s+S\s", (thread / "status").read_text(), re.M)
                                  for thread in threads) or threads != set(tasks.iterdir()):
            raise BlockingIOError("wizard helper busy")
    if not comm and sorted((scope / "cgroup.procs").read_text().split()) != sorted(pids):
        raise RuntimeError("service processes changed during measurement")
    return total


def pressure(scope: Path) -> bool:
    # Underestimate the operator total by ignoring the tiny edge processes.
    _, hindsight = _container("hindsight")
    try:
        rss = sum(_rss(_SYSTEM / (name + ".service")) for name in _UNITS)
    except BlockingIOError:
        print("Eva helper busy, skipped")
        return False
    rss += _rss(hindsight, "hindsight-api")
    stats = dict(line.split() for line in (scope / "memory.stat").read_text().splitlines())
    database = int((scope / "memory.current").read_text()) - int(stats["inactive_file"])
    if database <= 0:
        raise RuntimeError("database accounting unavailable")
    total = (rss + database) // _MIB
    print(f"Eva working set estimate {total} MiB, trigger {_TRIGGER_MIB} MiB")
    return total >= _TRIGGER_MIB


def sample(scope: Path, *, active_only: bool = False) -> tuple[int, int, int]:
    stats = {k: int(v) for k, v in (line.split() for line in (scope / "memory.stat").read_text().splitlines())}
    # Discount shared buffers, mapped pages, dirty writes and a working set.
    room = stats["file"] - sum(stats[k] for k in ("shmem", "file_mapped", "file_dirty", "file_writeback"))
    if active_only:
        room -= stats["inactive_file"]
    request = min(320, max(0, room // _MIB - 128))
    total = int((scope / "memory.current").read_text()) // _MIB
    swap = int((scope / "memory.swap.current").read_text())
    return total, swap, request if request >= 64 and not swap else 0


def run(apply: bool, *, if_needed: bool = False) -> None:
    cid, scope = target()
    before, swap, amount = sample(scope, active_only=if_needed)
    print(f"PostgreSQL cgroup {before} MiB, swap {swap} bytes, candidate {amount} MiB")
    if if_needed and not pressure(scope):
        return
    if not apply or not amount:
        return
    idle = docker("exec", cid, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
                  "-U", "postgres", "-d", "eva2", "-c", _IDLE)
    if idle == "f" and if_needed:
        print("Eva busy, skipped")
        return
    if idle != "t":
        raise RuntimeError("database or Eva still busy")
    if if_needed and not pressure(scope):
        return
    if target() != (cid, scope):
        raise RuntimeError("database changed")
    amount = min(amount, sample(scope, active_only=if_needed)[2])
    if not amount:
        return
    request = f"{amount}M swappiness=0\n".encode("ascii")
    fd = os.open(scope / "memory.reclaim", os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        try:
            if os.write(fd, request) != len(request):
                raise RuntimeError("short reclaim write, no retry")
        except OSError as error:
            if error.errno != errno.EAGAIN:
                raise
            print("Partial reclaim, no retry")
    finally:
        os.close(fd)
    after, swap, _ = sample(scope)
    print(f"After request of {amount} MiB, cgroup {after} MiB, swap {swap} bytes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", action="store_true", help="Request one reclaim after checking idle state")
    parser.add_argument("--if-needed", action="store_true", help="Require a high local Eva working set and skip busy periods")
    args = parser.parse_args()
    run(args.apply, if_needed=args.if_needed)

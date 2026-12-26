"""One bounded cgroup-v2 cache reclaim for the local Eva database. Dry run by default."""
import argparse
import errno
import os
from pathlib import Path
import re
import subprocess

_MIB = 1024 * 1024
_NAME = "eva2-local-postgres"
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
                OR (deadline>now() AND phase!='memory_storage_reserved')
                OR phase IN ('memory_retaining','memory_dream_dispatched','memory_storage_removing')))
 OR EXISTS (SELECT FROM eva_core.conversations WHERE updated_at>now()-interval '3 minutes')
);
"""
_IDLE = "BEGIN READ ONLY; SET LOCAL statement_timeout = '4s';" + _IDLE_QUERY + "ROLLBACK;"


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=10).strip()


def target() -> tuple[str, Path]:
    row = docker("inspect", "--type", "container", "--format", _INSPECT, _NAME)
    match = re.fullmatch(r"([0-9a-f]{64}) /eva2-local-postgres healthy eva2-local postgres ([1-9][0-9]*)", row)
    if not match:
        raise RuntimeError("local database identity or health differs")
    cid, pid = match.groups()
    path = f"/system.slice/docker-{cid}.scope"
    if Path(f"/proc/{pid}/cgroup").read_text().strip() != "0::" + path:
        raise RuntimeError("database is not in the expected local systemd scope")
    return cid, Path("/sys/fs/cgroup" + path)


def sample(scope: Path) -> tuple[int, int, int]:
    stats = {k: int(v) for k, v in (line.split() for line in (scope / "memory.stat").read_text().splitlines())}
    # Discount shared buffers, mapped pages, dirty writes and a working set.
    room = stats["file"] - sum(stats[k] for k in ("shmem", "file_mapped", "file_dirty", "file_writeback"))
    request = min(320, max(0, room // _MIB - 128))
    total = int((scope / "memory.current").read_text()) // _MIB
    swap = int((scope / "memory.swap.current").read_text())
    return total, swap, request if request >= 64 and not swap else 0


def run(apply: bool) -> None:
    cid, scope = target()
    before, swap, amount = sample(scope)
    print(f"PostgreSQL cgroup {before} MiB, swap {swap} bytes, candidate {amount} MiB")
    if not apply or not amount:
        return
    if docker("exec", cid, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
              "-U", "postgres", "-d", "eva2", "-c", _IDLE) != "t":
        raise RuntimeError("database or Eva still busy")
    if target() != (cid, scope):
        raise RuntimeError("database changed")
    amount = min(amount, sample(scope)[2])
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
    run(parser.parse_args().apply)

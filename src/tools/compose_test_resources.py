"""Recognize disposable Eva Compose processes without trusting command text."""

from pathlib import Path
import re


LIST_COMPOSE = [
    "docker", "ps", "--no-trunc", "--filter", "label=com.docker.compose.project",
    "--format", '{{.ID}} {{.Names}} {{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}}',
]


def isolated_groups(rows: str) -> tuple[set[str], set[str]]:
    """Only match the exact projects and services from test_clean_compose.sh."""
    groups: set[str] = set()
    databases: set[str] = set()
    for row in rows.splitlines():
        fields = row.split()
        if len(fields) != 4:
            continue
        cid, name, project, service = fields
        if not re.fullmatch(r"[a-f0-9]{64}", cid):
            continue
        if not re.fullmatch(r"eva-compose-ci-[0-9]+-[0-9]+|eva-rehearsal-[a-f0-9]{32}", project):
            continue
        if service not in {"core", "wizard", "postgres", "schema", "prepare"}:
            continue
        if not re.fullmatch(rf"{project}-{service}-(?:[0-9]+|run-[0-9a-f]+)", name):
            continue
        if service == "postgres":
            # Use one Docker measurement, not the shared pages of every backend.
            databases.add(name)
            continue
        groups.update((f"0::/system.slice/docker-{cid}.scope", f"0::/docker/{cid}"))
    return groups, databases


def isolated_process(pid: str, groups: set[str]) -> bool:
    if not groups or not pid.isdecimal():
        return False
    try:
        return (Path("/proc") / pid / "cgroup").read_text().strip() in groups
    except (OSError, UnicodeError):
        return False


def postgres_usage(stats: str, tests: set[str]) -> tuple[float, float]:
    home = probes = 0.0
    for line in stats.splitlines():
        # Parse only usage. A small value in KiB must never pick up the limit.
        match = re.match(r"(\S+)\s+(\d+(?:\.\d+)?)\s*(B|KiB|MiB|GiB|TiB)\s*(?:/|$)", line)
        if not match:
            continue
        name, amount, unit = match.groups()
        value = float(amount) * 1024 ** (("B", "KiB", "MiB", "GiB", "TiB").index(unit) - 2)
        if name == "eva2-local-postgres":
            home += value
        elif name in tests:
            probes += value
    return home, probes

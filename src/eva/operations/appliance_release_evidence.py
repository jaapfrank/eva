"""Public GitHub CI evidence for an exact, official Eva update commit."""

from __future__ import annotations

from http.client import HTTPException
import json
import re
import sys
from urllib.request import Request, urlopen

REPOSITORY_ID = 1324970870
WORKFLOW_ID = 437066570
API = "https://api.github.com/repos/jaapfrank/eva/actions/workflows/437066570/runs"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "Eva-appliance-updater",
}
MAX_BYTES = 1_048_576


class ReleaseEvidenceError(RuntimeError):
    """The candidate has no trustworthy, successful release check."""


def _query(sha: str) -> str:
    if re.fullmatch(r"[a-f0-9]{40}", sha) is None:
        raise ReleaseEvidenceError("De kandidaatversie is geen geldige volledige Git-SHA.")
    return f"{API}?branch=main&event=push&head_sha={sha}&per_page=10"


def _repo_id(value: object) -> int | None:
    candidate = value.get("id") if isinstance(value, dict) else None
    return candidate if type(candidate) is int else None


def verified_run(payload: object, sha: str) -> int:
    """Find the newest matching push run and require that it was successful."""
    runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
    if not isinstance(runs, list) or not runs or len(runs) > 10:
        raise ReleaseEvidenceError("Geen controleerbare GitHub-test voor deze Eva-versie.")
    matched = [
        item for item in runs if isinstance(item, dict)
        and type(item.get("workflow_id")) is int and item["workflow_id"] == WORKFLOW_ID
        and _repo_id(item.get("repository")) == REPOSITORY_ID
        and _repo_id(item.get("head_repository")) == REPOSITORY_ID
        and item.get("head_sha") == sha and item.get("head_branch") == "main"
        and item.get("event") == "push"
    ]
    if not matched or any(
        type(run.get(key)) is not int or run[key] <= 0
        for run in matched for key in ("run_number", "run_attempt", "id")
    ):
        raise ReleaseEvidenceError("Geen controleerbare GitHub-test voor deze Eva-versie.")
    run = max(matched, key=lambda row: (row["run_number"], row["run_attempt"], row["id"]))
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        raise ReleaseEvidenceError("De GitHub-test voor deze Eva-versie is nog niet groen.")
    return run["id"]


def require_green_release(sha: str) -> int:
    url = _query(sha)
    try:
        with urlopen(Request(url, headers=HEADERS), timeout=8) as response:
            if response.status != 200 or response.geturl() != url:
                raise ReleaseEvidenceError("Het adres van de GitHub-testcontrole is gewijzigd.")
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ReleaseEvidenceError("De GitHub-testcontrole kan niet veilig worden gelezen.")
        payload = json.loads(raw)
    except (OSError, ValueError, HTTPException) as error:
        raise ReleaseEvidenceError("De GitHub-testcontrole is niet bereikbaar of onleesbaar.") from error
    return verified_run(payload, sha)


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ReleaseEvidenceError("Geef precies één volledige Git-SHA op.")
        run_id = require_green_release(sys.argv[1])
    except ReleaseEvidenceError as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from None
    print(f"Officiële GitHub-test {run_id} is groen.")

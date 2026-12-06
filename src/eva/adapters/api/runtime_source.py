"""Loopback-only startup evidence for a Git-backed Eva process."""

import os
from pathlib import Path
import re
import subprocess

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

RUNTIME_SOURCE_PATH = "/internal/v1/runtime/source-commit"


def capture_source_commit(source_file: str) -> str | None:
    """Only identify a tracked, clean Eva package in the actual import checkout."""
    source = Path(source_file).resolve()

    def git(directory: Path, *args: str) -> str:
        # Don't allow a caller's Git environment to point at a different checkout.
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env["GIT_OPTIONAL_LOCKS"] = "0"
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(directory), *args],
            env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=2,
        ).stdout.strip()

    try:
        root = Path(git(source.parent, "rev-parse", "--show-toplevel")).resolve()
        relative = source.relative_to(root / "src/eva")
        tracked = "src/eva/" + relative.as_posix()
        before = git(root, "rev-parse", "--verify", "HEAD")
        git(root, "ls-files", "--error-unmatch", "--", tracked)
        if git(root, "status", "--porcelain", "--untracked-files=normal", "--", "src/eva"):
            return None
        after = git(root, "rev-parse", "--verify", "HEAD")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return before if before == after and re.fullmatch(r"[0-9a-f]{40}", before) else None


def install_runtime_source_route(app: FastAPI, source_file: str) -> None:
    # Called during process setup, never on a request after a checkout changes.
    commit = capture_source_commit(source_file)

    @app.get(RUNTIME_SOURCE_PATH, include_in_schema=False)
    def runtime_source(request: Request) -> PlainTextResponse:
        if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            return PlainTextResponse("", status_code=404, headers={"Cache-Control": "no-store"})
        return PlainTextResponse(
            commit or "", status_code=200 if commit else 503, headers={"Cache-Control": "no-store"},
        )

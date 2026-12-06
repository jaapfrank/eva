#!/usr/bin/env python3
"""Switch a standard local Eva Compose project between compatible, trusted images."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import gettempdir

from rehearse_compose_update import (
    REPOSITORY, RehearsalError, command, persistence_manifest, stage_config,
)

_APPS = ("core", "wizard")
_SUPPORT = ("prepare", "schema", "postgres")
_IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
_PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_CONTAINER = re.compile(r"[a-f0-9]{64}")


class UpdateBlocked(RuntimeError):
    """The existing project cannot safely be changed or verified."""


@contextmanager
def project_lock(project: str):
    """Prevent two invocations from moving the same local project image tag."""
    path = Path(gettempdir()) / f"eva-compose-update-{os.getuid()}-{project}.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "rb") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise UpdateBlocked("The project lock is not a private regular file.")
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise UpdateBlocked("Another update is using this Compose project.") from error
        yield


def image_id(reference: str) -> str:
    return command("docker", "image", "inspect", "--format", "{{.Id}}", reference, capture=True, timeout=15)


class RuntimeProject:
    def __init__(self, project: str):
        self.project = project
        self.file = REPOSITORY / "compose.yaml"
        self.tag = f"eva-compose:{project}"
        self.cli = (
            "docker", "compose", "--env-file", "/dev/null", "--project-name", project,
            "--project-directory", str(REPOSITORY), "-f", str(self.file),
        )
        self.hashes: dict[str, str] = {}

    def compose(self, *args: str, **kwargs):
        return command(*self.cli, *args, **kwargs)

    def verify_config(self):
        rendered = json.loads(self.compose("config", "--format", "json", capture=True, timeout=20))
        # Reuse the stock topology/volume validation without using its
        # disposable network/port rewrites. This command never brings down a project.
        stage_config(rendered, self.project, self.tag)
        if any(rendered["services"][name].get("image") != self.tag for name in (*_APPS, "prepare", "schema")):
            raise UpdateBlocked("The project does not use the stock image tag.")
        hashes = dict(row.split() for row in self.compose("config", "--hash", "*", capture=True, timeout=20).splitlines())
        if set(hashes) != {*_APPS, *_SUPPORT} or not all(_CONTAINER.fullmatch(x) for x in hashes.values()):
            raise UpdateBlocked("The stock Compose configuration could not be verified.")
        self.hashes = hashes

    def snapshot(self, service: str) -> tuple[str, str, str]:
        container = self.compose("ps", "--all", "--quiet", service, capture=True, timeout=15)
        if not _CONTAINER.fullmatch(container):
            raise UpdateBlocked(f"Expected one existing {service} container.")
        columns = (
            "{{.Image}}",
            '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}',
            '{{index .Config.Labels "com.docker.compose.project"}}',
            '{{index .Config.Labels "com.docker.compose.service"}}',
            '{{index .Config.Labels "com.docker.compose.config-hash"}}',
        )
        row = command("docker", "inspect", "--format", " ".join(columns), container, capture=True, timeout=15).split()
        if len(row) != 5 or row[2:] != [self.project, service, self.hashes[service]] or not _IMAGE.fullmatch(row[0]):
            raise UpdateBlocked(f"The running {service} container does not match the stock project configuration.")
        return container, row[0], row[1]

    def ready(self) -> bool:
        result = self.compose("exec", "-T", "core", "python", "-c",
            "from urllib.error import HTTPError\n"
            "from urllib.request import urlopen\n"
            "try:\n"
            "    with urlopen('http://127.0.0.1:44710/readyz', timeout=5) as response:\n"
            "        print(response.status)\n"
            "except HTTPError as error:\n"
            "    if error.code != 503: raise\n"
            "    print(503)\n",
            capture=True, timeout=15)
        if result not in {"200", "503"}:
            raise UpdateBlocked("Core readiness could not be checked.")
        return result == "200"

    def switch_tag(self, before: str, after: str):
        if image_id(self.tag) != before:
            raise UpdateBlocked("The project image tag changed outside this update.")
        command("docker", "image", "tag", after, self.tag, timeout=15)
        if image_id(self.tag) != after:
            raise UpdateBlocked("The project image tag could not be verified.")

    def restart(self, service: str, wait: int):
        self.compose("up", "--detach", "--force-recreate", "--wait", "--wait-timeout", str(wait),
                     "--no-deps", "--no-build", "--pull", "never", service, timeout=wait + 20)


def update(project: str, baseline: str, candidate: str, wait: int) -> int:
    with project_lock(project):
        stack = RuntimeProject(project)
        if image_id(baseline) != baseline or image_id(candidate) != candidate or image_id(stack.tag) != baseline:
            raise UpdateBlocked("The exact local images and previous project tag do not match.")
        if persistence_manifest(baseline) != persistence_manifest(candidate):
            raise UpdateBlocked("The persistence contract differs; a runtime-only update was refused.")
        stack.verify_config()
        previous = {service: stack.snapshot(service) for service in (*_APPS, *_SUPPORT)}
        if any(previous[service][1:] != (baseline, "healthy") for service in _APPS) or previous["postgres"][2] != "healthy":
            raise UpdateBlocked("The previous Core, Wizard and PostgreSQL are not healthy.")
        ready_before = stack.ready()
        touched: list[str] = []

        def verify_untouched():
            services = set(previous).difference(touched)
            if any(stack.snapshot(service) != previous[service] for service in services):
                raise UpdateBlocked("An untouched service changed outside this update.")

        def verify_app(service: str, image: str):
            if stack.snapshot(service)[1:] != (image, "healthy"):
                raise UpdateBlocked(f"{service} did not become healthy on the expected image.")
            if service == "core" and ready_before and not stack.ready():
                raise UpdateBlocked("Core lost readiness after the update.")

        verify_untouched()
        try:
            # Mutating the tag can succeed even if Docker's reply or the
            # follow-up inspect fails. Recovery must cover this first write.
            stack.switch_tag(baseline, candidate)
            for service in _APPS:
                verify_untouched()
                if image_id(stack.tag) != candidate:
                    raise UpdateBlocked("The project image tag changed outside this update.")
                touched.append(service)
                stack.restart(service, wait)
                verify_app(service, candidate)
            for service in _APPS:
                verify_app(service, candidate)
            verify_untouched()
            if image_id(stack.tag) != candidate:
                raise UpdateBlocked("The candidate image tag no longer matches.")
        except (UpdateBlocked, RehearsalError, subprocess.SubprocessError, OSError, KeyboardInterrupt):
            verify_untouched()
            observed = image_id(stack.tag)
            if observed == candidate:
                stack.switch_tag(candidate, baseline)
            elif observed != baseline:
                raise UpdateBlocked("The project tag points to a different image; refusing to overwrite it.")
            for service in touched:
                stack.restart(service, wait)
                verify_app(service, baseline)
            verify_untouched()
            if image_id(stack.tag) != baseline:
                raise UpdateBlocked("The exact previous tag could not be confirmed.")
            print("Candidate rejected; exact baseline recovered on the existing project.")
            return 1
        print("Exact candidate healthy on the existing project.")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", help="Existing project created with the stock Eva compose.yaml")
    parser.add_argument("baseline", help="Trusted full SHA-256 ID currently running")
    parser.add_argument("candidate", help="Trusted full SHA-256 ID already available locally")
    parser.add_argument("--wait", type=int, default=60)
    parser.add_argument("--apply", action="store_true", help="Explicitly allow replacing services of the named project")
    args = parser.parse_args()
    if (not args.apply or not _PROJECT.fullmatch(args.project) or not _IMAGE.fullmatch(args.baseline)
            or not _IMAGE.fullmatch(args.candidate) or args.baseline == args.candidate or not 10 <= args.wait <= 180):
        parser.error("Use --apply, an existing local project, two distinct full image IDs, and a bounded wait.")
    try:
        # A local project lock does not coordinate machines on a remote engine.
        if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
            raise UpdateBlocked("An explicitly redirected Docker endpoint is not supported.")
        endpoint = command("docker", "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}',
                           capture=True, timeout=15)
        if not endpoint.startswith("unix:///"):
            raise UpdateBlocked("A local Unix-socket Docker context is required.")
        return update(args.project, args.baseline, args.candidate, args.wait)
    except (OSError, ValueError, UpdateBlocked, RehearsalError, subprocess.SubprocessError) as error:
        print(f"Update stopped; recovery was not confirmed: {error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

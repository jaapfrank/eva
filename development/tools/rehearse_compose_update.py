#!/usr/bin/env python3
"""Exercise two local Eva images on disposable Compose state, never on a live project."""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

REPOSITORY = Path(__file__).resolve().parents[2]
APP = ("prepare", "schema", "core", "wizard")
SUPPORT = ("prepare", "schema", "postgres")
MOUNTS = {
    "prepare": {"core-data", "wizard-data", "db-password", "schema-admin"},
    "schema": {"core-data", "schema-admin"},
    "core": {"core-data"},
    "wizard": {"wizard-data"},
    "postgres": {"postgres-data", "db-password"},
}
NETWORKS = {"application", "database"}
SAFE_SERVICE_KEYS = {
    "build", "command", "depends_on", "entrypoint", "environment", "healthcheck", "image",
    "init", "network_mode", "networks", "ports", "restart", "security_opt",
    "user", "volumes",
}


class RehearsalError(RuntimeError):
    pass


def command(*args: str, capture: bool = False, timeout: int = 100) -> str:
    result = subprocess.run(
        args, check=True, stdout=subprocess.PIPE if capture else None,
        text=True, timeout=timeout,
    )
    return result.stdout.strip() if capture else ""


def stage_config(config: dict, project: str, image: str) -> dict:
    volumes = set().union(*MOUNTS.values())
    if (set(config) - {"x-eva-image"} != {"name", "services", "networks", "volumes"}
            or config["name"] != project or set(config["services"]) != {*APP, "postgres"}
            or set(config["volumes"]) != volumes or set(config["networks"]) != NETWORKS):
        raise RehearsalError("Unexpected Compose resources; refusing to run the rehearsal.")
    config = deepcopy(config)
    config.pop("x-eva-image", None)
    for name, volume in config["volumes"].items():
        if volume != {"name": f"{project}_{name}"}:
            raise RehearsalError("The rehearsal requires project-owned local volumes.")
    for name, network in config["networks"].items():
        if (set(network) - {"name", "internal", "ipam"} or network.get("ipam") not in (None, {})
                or network["name"] != f"{project}_{name}"):
            raise RehearsalError("The rehearsal requires project-owned networks.")
        network["internal"] = True
    for name, service in config["services"].items():
        if (set(service) - SAFE_SERVICE_KEYS or service.get("entrypoint") is not None
                or service.get("network_mode") not in (None, "none")):
            raise RehearsalError(f"Unexpected privileges or networking in {name}.")
        mounts = service.get("volumes", [])
        if (len(mounts) != len(MOUNTS[name])
                or {mount.get("source") for mount in mounts} != MOUNTS[name]
                or any(mount.get("type") != "volume" or mount.get("volume") not in (None, {})
                       or set(mount) - {"type", "source", "target", "read_only", "volume"}
                       for mount in mounts)):
            raise RehearsalError(f"Unexpected storage in {name}.")
        service.pop("ports", None)
        service.pop("build", None)
        if name in APP:
            service["image"] = image
        if name in ("core", "wizard"):
            service["restart"] = "no"
    if not re.fullmatch(r"docker\.io/library/postgres@sha256:[0-9a-f]{64}",
                        config["services"]["postgres"]["image"]):
        raise RehearsalError("The rehearsal requires an exact PostgreSQL image digest.")
    return config



# A rehearsal reuses the already provisioned fixture. Don't silently exercise
# a mixed migration/credential update as a runtime-only change.
PERSISTENCE_MANIFEST = r'''
from hashlib import sha256
from pathlib import Path
roots = (
    "deploy/alembic.ini",
    "deploy/migrations",
    "deploy/schemas",
    "src/eva/operations/install_schema.py",
    "src/eva/operations/migration_admission.py",
    "src/eva/operations/installer_identity_storage.py",
    "src/eva/bootstrap/compose_appliance.py",
    "src/eva/bootstrap/compose_database_role.py",
)
digest = sha256()
for root in map(Path, roots):
    if not root.exists():
        raise SystemExit("Required persistence contract file missing")
    files = sorted(path for path in root.rglob("*")
                   if path.is_file() and "__pycache__" not in path.parts
                   and path.suffix != ".pyc") if root.is_dir() else [root]
    if not files:
        raise SystemExit("Required persistence contract directory empty")
    for path in files:
        digest.update(str(path).encode() + b"\0" + sha256(path.read_bytes()).digest())
print(digest.hexdigest())
'''


def persistence_manifest(image: str) -> str:
    value = command(
        "docker", "run", "--rm", "--pull", "never", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--workdir", "/opt/eva", "--entrypoint", "python", image,
        "-I", "-S", "-c", PERSISTENCE_MANIFEST, capture=True, timeout=30,
    )
    if not re.fullmatch(r"[a-f0-9]{64}", value):
        raise RehearsalError("Could not verify the persistence contract.")
    return value


def rehearse(baseline: str, candidate: str, wait: int) -> int:
    for image in (baseline, candidate):
        if command("docker", "image", "inspect", "--format", "{{.Id}}", image, capture=True) != image:
            raise RehearsalError("Could not verify the exact local image.")
    if persistence_manifest(baseline) != persistence_manifest(candidate):
        raise RehearsalError("Persistence contract changed; runtime-only rehearsal refused.")
    project = f"eva-rehearsal-{uuid4().hex}"
    cli = ("docker", "compose", "--env-file", "/dev/null", "--project-name", project)
    with TemporaryDirectory(prefix="eva-rehearsal-") as work:
        source = json.loads(command(
            *cli, "-f", str(REPOSITORY / "compose.yaml"), "config", "--format", "json",
            capture=True,
        ))
        old_file = Path(work) / "baseline.json"
        new_file = Path(work) / "candidate.json"
        for path, image in ((old_file, baseline), (new_file, candidate)):
            path.write_text(json.dumps(stage_config(source, project, image)), encoding="utf-8")
        old, new = (*cli, "-f", str(old_file)), (*cli, "-f", str(new_file))
        start = ("up", "--detach", "--wait", "--wait-timeout", str(wait), "--no-build",
                 "--pull", "never")
        replace = (*start, "--no-deps")

        def identifier(stack: tuple[str, ...], service: str) -> str:
            result = command(*stack, "ps", "--all", "--quiet", service, capture=True)
            if not re.fullmatch(r"[a-f0-9]{64}", result):
                raise RehearsalError(f"Could not identify exactly one {service} container.")
            return result

        def verify(stack: tuple[str, ...], service: str, image: str) -> None:
            value = command("docker", "inspect", "--format", "{{.Image}} {{.State.Health.Status}}",
                            identifier(stack, service), capture=True)
            if value != f"{image} healthy":
                raise RehearsalError(f"{service} did not become healthy on the exact image.")

        def unchanged(ids: dict[str, str]) -> None:
            if any(identifier(old, service) != cid for service, cid in ids.items()):
                raise RehearsalError("A rehearsal replaced a protected service.")

        try:
            command(*old, "pull", "postgres", timeout=180)
            command(*old, *start, timeout=wait + 30)
            for service in ("core", "wizard"):
                verify(old, service, baseline)
            stable = {service: identifier(old, service) for service in SUPPORT}
            # Bring up Core first. A failed Core candidate never replaces a healthy Wizard.
            original_wizard = identifier(old, "wizard")
            touched = ["core"]
            try:
                command(*new, *replace, "core", timeout=wait + 30)
                verify(new, "core", candidate)
                touched.append("wizard")
                command(*new, *replace, "wizard", timeout=wait + 30)
                for service in touched:
                    verify(new, service, candidate)
                unchanged(stable)
            except (RehearsalError, subprocess.SubprocessError) as error:
                print(f"Candidate rejected: {error}", flush=True)
                failed = touched[-1]
                try:
                    state = command(
                        "docker", "inspect", "--format", "{{.Image}} {{.State.Status}} {{.State.ExitCode}}",
                        identifier(new, failed), capture=True,
                    ).split()
                except (RehearsalError, subprocess.SubprocessError):
                    state = []
                if len(state) == 3 and state[0] == candidate:
                    print(f"Candidate {failed}: {state[1]}, exit code {state[2]}", flush=True)
                # Reuse the exact baseline image and the existing rehearsal volumes.
                command(*old, *replace, *touched, timeout=wait + 30)
                for service in ("core", "wizard"):
                    verify(old, service, baseline)
                unchanged(stable if "wizard" in touched else {**stable, "wizard": original_wizard})
                print("Verified exact baseline recovery in the disposable project.", flush=True)
                return 1
            print("Both candidate services passed staging on the existing rehearsal database.")
            return 0
        finally:
            command(*old, "down", "--volumes", "--remove-orphans", timeout=80)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", help="Locally available baseline image ID (sha256:...)")
    parser.add_argument("candidate", help="Locally available candidate image ID (sha256:...)")
    parser.add_argument("--wait", type=int, default=60, help="Health wait in seconds (10–180)")
    args = parser.parse_args()
    if (not all(re.fullmatch(r"sha256:[0-9a-f]{64}", value)
                for value in (args.baseline, args.candidate))
            or args.baseline == args.candidate or not 10 <= args.wait <= 180):
        parser.error("Use two distinct full sha256 image IDs and a bounded wait.")
    try:
        return rehearse(args.baseline, args.candidate, args.wait)
    except (OSError, ValueError, RehearsalError, subprocess.SubprocessError) as error:
        print(f"Rehearsal blocked or not verified: {error}", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

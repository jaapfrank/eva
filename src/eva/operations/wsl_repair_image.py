"""Offline, source-only WSL snapshots for the existing runtime repair sandbox."""
import base64
from dataclasses import replace
import hashlib
from importlib.metadata import distribution
import io
import re
import subprocess
import sysconfig
import tarfile
import tempfile
from pathlib import Path

from eva.contracts.canonical_json import canonical_json_bytes
from eva.operations.component_evaluation import ComponentEvaluator, EvaluationConfig
from eva.operations.reviewed_component_application import _artifact
from eva.operations.runtime_repair_evaluation import (
    _RUNNER, _case_result, _matches, _repair_call, validate_repair_candidate, validate_repair_oracle,
)

# Locally provisioned python:3.12.16-slim-bookworm. Never resolve a mutable tag.
_BASE = "sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_MODULE = re.compile(r"(?:[A-Za-z_]\w*/)*[A-Za-z_]\w*\.py", re.ASCII)
_DOCKERFILE = f"""FROM {_BASE}
COPY dependencies/ /usr/local/lib/python3.12/site-packages/
COPY sources/ /opt/eva/src/eva/
"""
# Only wheel-recorded code required by the common contract, DB and API imports.
_PACKAGES = ("pydantic", "pydantic-core", "typing-extensions", "typing-inspection",
             "annotated-types", "SQLAlchemy", "fastapi", "starlette", "annotated-doc",
             "opentelemetry-api", "anyio", "idna")


def _dependencies():
    site = Path(sysconfig.get_path("purelib")).resolve()
    for package in _PACKAGES:
        for entry in distribution(package).files or ():
            if entry.suffix not in {".py", ".so"}:
                continue
            path = site / entry
            if (not path.is_relative_to(site) or ".." in entry.parts or path.resolve() != path
                    or entry.locate() != path or not entry.hash or entry.hash.mode != "sha256"):
                raise ValueError("untrusted runtime dependency")
            data = path.read_bytes()
            if base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode() != entry.hash.value:
                raise ValueError("runtime dependency differs from installed wheel")
            yield str(entry), data


def build_snapshot(sources: dict[str, bytes]) -> str:
    """Build only from caller-captured Eva modules and trusted local wheel bytes."""
    if not sources or any(not isinstance(path, str) or not _MODULE.fullmatch(path)
                          or not isinstance(data, bytes) for path, data in sources.items()):
        raise ValueError("expected only relative Eva Python modules")
    env = {"PATH": "/usr/bin:/bin", "DOCKER_BUILDKIT": "0"}
    def docker(*args, stdin=subprocess.DEVNULL):
        return subprocess.run(["docker", *args], env=env, stdin=stdin, capture_output=True,
                              check=True, timeout=120).stdout.decode().strip()

    if docker("image", "inspect", "--format", "{{.Id}}", _BASE) != _BASE:
        raise ValueError("pinned local Python image unavailable")
    with tempfile.TemporaryFile() as context:
        with tarfile.open(fileobj=context, mode="w") as archive:
            def add(name, data):
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), 0o444
                archive.addfile(info, io.BytesIO(data))
            add("Dockerfile", _DOCKERFILE.encode())
            for path, data in _dependencies():
                add("dependencies/" + path, data)
            for path in sorted(sources):
                add("sources/" + path, sources[path])
        context.seek(0)
        image = docker("build", "--quiet", "--network=none", "--pull=false", "-", stdin=context.fileno())
    if not _IMAGE.fullmatch(image) or image == _BASE:
        raise ValueError("invalid WSL repair image identity")
    return image


def verify_snapshot(target: dict, candidate: dict, image: str, config: EvaluationConfig) -> bool:
    """Replay the approved host oracle against installed bytes, without source overlays."""
    if not _IMAGE.fullmatch(image) or not isinstance(config, EvaluationConfig):
        raise ValueError("immutable snapshot and trusted evaluation limits required")
    candidate = validate_repair_candidate(target, candidate)
    _, criteria = _artifact(target["criteria"])
    _, raw = _artifact(criteria["oracle"])
    oracle = validate_repair_oracle(target, raw)
    changed = {f["path"]: f["candidate_sha256"] for f in candidate["files"]}
    binding = {"target_id": target["target_id"], "sources": {**target["sources"], **changed},
               "criteria_sha256": target["criteria"]["sha256"]}
    executor = ComponentEvaluator(replace(config, image=image))
    # Transport only the parsed call and binding in private container tmpfs. Never
    # pass expected values, the original directory, or candidate source bytes.
    runner = _RUNNER.replace("pathlib.Path('/repair/", "pathlib.Path('/tmp/repair/")
    setup = ("from pathlib import Path\nroot=Path('/tmp/repair');root.mkdir()\n"
             "(root/'binding.json').write_bytes({!r})\n")
    executed, passed = set(), True
    for case in oracle["cases"]:
        call = _repair_call(case["driver_source"], binding["sources"])
        data = canonical_json_bytes({**binding, "case_id": case["id"], "call": call})
        script = setup.format(data) + runner
        output = executor._container(image, ("/usr/local/bin/python", "-c", script))
        result = _case_result(output, target=target, criteria_sha256=binding["criteria_sha256"],
                              case_id=case["id"])
        executed.update(result["executed_sources"])
        passed &= _matches(result["outcome"], case["expected"])
    return passed and changed.keys() <= executed

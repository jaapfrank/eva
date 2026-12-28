"""Release pins, failed staging and restoration without a network or a live venv."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"


def load_tool(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_appliance_pins_match_on_both_architectures():
    tool = load_tool(DEPLOY / "release/check_design.py")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]

    def pins(name):
        versions, hashes, errors = tool.parse_lock((DEPLOY / f"requirements-{name}.lock").read_text())
        assert not errors and all(len(items) == 1 for items in hashes.values())
        return versions

    amd64 = pins("4d") | pins("optional-models") | pins("appliance")
    assert pins("appliance-arm64") == amd64
    for dep in project["dependencies"] + project["optional-dependencies"]["optional-models"]:
        name, version = dep.split("==")
        assert amd64[name.split("[")[0].lower()] == version
    assert {"faster-whisper", "onnxruntime", "edge-tts", "vosk"} <= amd64.keys()


def test_gate_rejects_conflicting_shared_pins_and_old_entrypoints(monkeypatch):
    tool = load_tool(DEPLOY / "release/check_design.py")
    assert tool.supply_gate(ROOT)["errors"] == []
    original = Path.read_text

    def stale(path, *args, **kwargs):
        data = original(path, *args, **kwargs)
        if path.name == "gate-toolchain.requirements.lock":
            return data.replace("aiohttp==", "aiohttp==0.")
        if path.name == "gate-toolchain.lock.json":
            value = json.loads(data)
            value["boundEntrypoints"][0]["version"] = "0.0.0"
            return json.dumps(value)
        return data

    monkeypatch.setattr(Path, "read_text", stale)
    errors = {row["code"] for row in tool.supply_gate(ROOT)["errors"]}
    assert {"conflicting_dependency", "gate_entrypoint_versions"} <= errors


@pytest.mark.skipif(sys.platform != "linux", reason="Linux appliance requires renameat2")
def test_failed_staging_and_failed_merge_preserve_original_packages(tmp_path, monkeypatch):
    tool = load_tool(DEPLOY / "appliance/stage-runtime-dependencies.py")
    env = tmp_path / "venv"
    (env / "bin").mkdir(parents=True)
    (env / "pyvenv.cfg").write_text("version_info = 3.12\n")
    package = env / "package"
    package.write_text("before")
    helper = b'if [ "${2:-}" = --probe ]; then exit 10; fi\necho updated > "$(dirname "$1")/../package"\n'
    monkeypatch.setattr(tool.subprocess, "check_output", lambda cmd: helper + b"exit 3\n")
    with pytest.raises(subprocess.CalledProcessError):
        tool.stage(env, tmp_path, "fixture")
    assert package.read_text() == "before"
    assert not list(tmp_path.glob(".eva-stage-*"))
    monkeypatch.setattr(tool.subprocess, "check_output", lambda cmd: helper)
    backup = tool.stage(env, tmp_path, "fixture")
    assert package.read_text() == "updated\n"
    monkeypatch.setattr(sys, "argv", ["stage", "rollback", str(env), str(backup)])
    tool.main()
    assert package.read_text() == "before"
    assert not backup.exists()

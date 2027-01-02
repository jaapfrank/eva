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
@pytest.mark.parametrize("outdated", ["install-runtime-dependencies.sh", "install-native-runtime.sh"])
def test_failed_staging_and_failed_merge_preserve_original_packages(tmp_path, monkeypatch, outdated):
    tool = load_tool(DEPLOY / "appliance/stage-runtime-dependencies.py")
    env = tmp_path / "venv"
    (env / "bin").mkdir(parents=True)
    (env / "pyvenv.cfg").write_text("version_info = 3.12\n")
    package = env / "package"
    package.write_text("before")
    helper = b'if [ "${2:-}" = --probe ]; then exit 10; fi\necho updated > "$(dirname "$1")/../package"\n'
    def export(repo, revision, dest):
        folder = dest / "deploy/appliance"
        folder.mkdir(parents=True)
        for name in ("install-runtime-dependencies.sh", "install-native-runtime.sh"):
            body = helper if name == outdated else b"exit 0\n"
            (folder / name).write_bytes(body + (b"exit 3\n" if fail else b""))

    fail = True
    monkeypatch.setattr(tool, "export_sources", export)
    with pytest.raises(subprocess.CalledProcessError):
        tool.stage(env, tmp_path, "fixture")
    assert package.read_text() == "before"
    assert not list(tmp_path.glob(".eva-stage-*"))
    fail = False
    backup = tool.stage(env, tmp_path, "fixture")
    assert package.read_text() == "updated\n"
    monkeypatch.setattr(sys, "argv", ["stage", "rollback", str(env), str(backup)])
    tool.main()
    assert package.read_text() == "before"
    assert not backup.exists()


@pytest.mark.skipif(sys.platform != "linux" or sys.version_info[:2] != (3, 12), reason="Linux appliance")
def test_first_upgrade_uses_worker_from_venv_without_recursing(tmp_path):
    import os
    import venv

    target = tmp_path / "venv"
    venv.EnvBuilder(with_pip=False).create(target)
    (target / "lib/python3.12/site-packages/eva-runtime.sha256").write_text("fixture")
    worker = target / "bin/eva-worker-rs"
    worker.write_text('#!/bin/sh\necho "$1 $2 $EVA_DELEGATED_WORK_HEALTH_HOST $EVA_DELEGATED_WORK_HEALTH_PORT"\n')
    worker.chmod(0o755)
    python = target / "bin/python"
    command = [str(python), "-m", "eva.bootstrap.delegated_work_service"]
    env = {"PATH": os.defpath, "PYTHONPATH": str(ROOT / "src"), "EVA_DELEGATED_WORKER_ID": "eva2-local-worker"}
    assert subprocess.check_output(command, env=env, text=True).strip() == f"--python {python} 127.0.0.1 44718"
    for flag in ("--native-plan", "--native-drain", "--check"):
        # No dependencies in this fixture. Child calls must reach Python, never exec the supervisor.
        attempt = subprocess.run(command + [flag], env=env, capture_output=True)
        assert attempt.returncode and b"--python" not in attempt.stdout


@pytest.mark.skipif(sys.platform != "linux" or sys.version_info[:2] != (3, 12), reason="Linux appliance")
def test_reader_follows_verified_runtime_switch_and_rollback(tmp_path):
    import hashlib
    import shutil
    import venv

    native = pytest.importorskip("eva_text_rs")
    tool = load_tool(DEPLOY / "appliance/stage-runtime-dependencies.py")
    main, reader, candidate = [tmp_path / name for name in ("main", "reader", "candidate")]
    site = Path("lib/python3.12/site-packages")
    pcm = site / "eva_text_rs.so"
    for folder in (main, reader, candidate):
        venv.EnvBuilder(with_pip=False).create(folder)
        shutil.copyfile(native.__file__, folder / pcm)
    installer = tmp_path / "install-native-runtime.sh"
    shutil.copyfile(DEPLOY / "appliance" / installer.name, installer)
    (tmp_path / "build-native-runtime.sh").write_text('if [[ "$1" == --key ]]; then echo fixture; fi\n')
    worker = main / "bin/eva-worker-rs"
    worker.touch(mode=0o755)
    paths = [main / site / "eva_dialogue_rs.so", main / pcm, worker]
    paths[0].touch()
    checks = "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in paths)
    (main / site / "eva-runtime.sha256").write_text("# fixture\n" + checks)
    cmd = ["bash", installer, main / "bin/python", "--reader", reader / "bin/python"]
    subprocess.run(cmd, check=True)
    subprocess.run(cmd, check=True)
    original = (main / pcm).stat().st_ino
    assert (reader / pcm).samefile(main / pcm)
    tool.exchange(main, candidate)
    assert (reader / pcm).samefile(main / pcm) and (reader / pcm).stat().st_ino != original
    tool.exchange(main, candidate)
    assert (reader / pcm).stat().st_ino == original
    assert not (reader / site / "eva_dialogue_rs.so").exists()

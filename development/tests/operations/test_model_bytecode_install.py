"""Simulate confirmed wheel metadata in an empty appliance venv, without a package index."""
import base64
import hashlib
import importlib.util
import subprocess
import sys
import venv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or sys.version_info[:2] != (3, 12), reason="Linux appliance installer"
)


def test_late_sdk_bytecode_only_for_installed_pinned_files(tmp_path):
    env = tmp_path / "venv"
    venv.EnvBuilder(with_pip=False).create(env)
    site = env / "lib/python3.12/site-packages"
    deploy = tmp_path / "deploy"
    installer = deploy / "appliance/install-runtime-dependencies.sh"
    installer.parent.mkdir(parents=True)
    source = (ROOT / "deploy/appliance" / installer.name).read_text()
    overlay = tmp_path / "overlay.json"
    installer.write_text(source.replace("/opt/eva/effective-dependency.json", str(overlay)))
    packages = {"genai-prices": "genai_prices/data.py", "openai": "openai/resources/responses/responses.py"}
    pins = "".join(f"{name}==1.0 --hash=sha256:{'a' * 64}\n" for name in packages)
    for lock in ("4d", "optional-models", "appliance", "appliance-arm64"):
        (deploy / f"requirements-{lock}.lock").write_text(pins if lock in {"4d", "appliance-arm64"} else "")
    fail_on_import = b'raise RuntimeError("installation must never import any SDK")\n'
    digest = base64.urlsafe_b64encode(hashlib.sha256(fail_on_import).digest()).rstrip(b"=").decode()
    for package, relative in packages.items():
        metadata = site / f"{package.replace('-', '_')}-1.0.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {package}\nVersion: 1.0\n")
        (metadata / "RECORD").write_text(f"{relative},sha256={digest},{len(fail_on_import)}\n")
        (site / relative).parent.mkdir(parents=True)

    def install(*flags):
        subprocess.run(["bash", installer, env / "bin/python", *flags], check=True,
                       env={"PATH": "/usr/bin:/bin", "PIP_NO_INDEX": "1"})

    prices, responses = (site / filename for filename in packages.values())
    first, second = (Path(importlib.util.cache_from_source(str(file))) for file in (prices, responses))
    install()  # Neither module is present.
    prices.write_bytes(fail_on_import)
    responses.write_bytes(b"changed = True")
    install("--probe")
    assert not first.exists() and not second.exists()
    overlay.touch()
    install()
    assert not first.exists()
    overlay.unlink()
    install()
    assert first.is_file() and not second.exists()
    first_time = first.stat().st_mtime_ns
    responses.write_bytes(fail_on_import)
    elsewhere = tmp_path / "outside"
    elsewhere.mkdir()
    second.parent.symlink_to(elsewhere, target_is_directory=True)
    install()
    assert not list(elsewhere.iterdir())
    second.parent.unlink()
    install()
    assert second.is_file() and first.stat().st_mtime_ns == first_time

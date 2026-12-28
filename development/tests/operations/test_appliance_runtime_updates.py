from pathlib import Path
import textwrap

import pytest
import yaml

from eva.operations.appliance_setup import HINDSIGHT_IMAGES_BY_ARCH

ROOT = Path(__file__).resolve().parents[3]
APPLIANCE = ROOT / "deploy/appliance"


def test_first_boot_and_wizard_use_the_same_hindsight_images():
    installer = (APPLIANCE / "firstboot-install-eva.sh").read_text()
    assert set(HINDSIGHT_IMAGES_BY_ARCH) == {"amd64", "arm64"}
    assert len(set(HINDSIGHT_IMAGES_BY_ARCH.values())) == 2
    for image in HINDSIGHT_IMAGES_BY_ARCH.values():
        assert f'HINDSIGHT_IMG="{image}"' in installer
    configs = [yaml.safe_load((ROOT / "deploy/living-core" / name).read_text())
               for name in ("stack.compose.yml", "hindsight.compose.yml")]
    assert len({doc["services"]["hindsight"]["image"] for doc in configs}) == 1


def test_sherpa_staging_rejects_bad_download_before_replacing_either_library(tmp_path, monkeypatch):
    import sys
    import urllib.request
    from io import BytesIO

    script = (APPLIANCE / "update-eva.sh").read_text()
    body = script.split("<<'EVA_SHERPA_FETCH_PY'", 1)[1].split("\n", 1)[1].split("\nEVA_SHERPA_FETCH_PY", 1)[0]
    target = tmp_path / "lib"
    target.mkdir()
    for name in ("libonnxruntime.so", "libsherpa-onnx-c-api.so"):
        (target / name).write_bytes(b"installed")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: BytesIO(b"incomplete"))
    monkeypatch.setattr(sys, "argv", ["test", str(tmp_path)])
    with pytest.raises(ValueError, match="Unexpected Sherpa download"):
        exec(compile(textwrap.dedent(body), "sherpa-installer", "exec"), {})
    assert [p.read_bytes() for p in target.iterdir()] == [b"installed", b"installed"]

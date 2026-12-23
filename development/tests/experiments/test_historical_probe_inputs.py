"""Offline checks for historical probes. Do not mount credentials or contact services."""
from __future__ import annotations

import hashlib
from importlib import import_module
from pathlib import Path
import subprocess
import sys

import pytest

from benchmark.inspect_ai_v1 import p1_usage_attestor as fixture


ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = ROOT / "development/archive/history/eva2/experiments"


@pytest.mark.parametrize("name", ["received-input", "private-result-return"])
def test_historical_installer_requires_explicit_media_environment(name):
    script = ROOT / "development/evidence/product" / f"{name}-installation-20260922.py"
    result = subprocess.run(
        [sys.executable, "-I", str(script)], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 2 and "--media-env" in result.stderr


def test_usage_fixture_checks_digest_and_never_evaluates_source(tmp_path):
    source = tmp_path / "source.py"
    marker = tmp_path / "executed"
    raw = Path(fixture.__file__).read_bytes()
    source.write_bytes(raw + f"\nopen({str(marker)!r}, 'w').close()\n".encode())
    with pytest.raises(ValueError, match="digest"):
        fixture.load_attestor(source, hashlib.sha256(raw).hexdigest())
    factory = fixture.load_attestor(source, hashlib.sha256(source.read_bytes()).hexdigest())
    assert factory is fixture._RawSseUsageAttestor and not marker.exists()
    attestor = factory()
    attestor.feed(b'data: {"type":"response.completed","response":{"status":"completed",'
                  b'"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}}\n')
    assert attestor.finish().total_tokens == 5
    changed = raw.replace(
        b"class _RawSseUsageAttestor:",
        f"class _RawSseUsageAttestor:\n    open({str(marker)!r}, 'w').close()".encode(),
    )
    source.write_bytes(changed)
    with pytest.raises(ValueError, match="Unsupported"):
        fixture.load_attestor(source, hashlib.sha256(changed).hexdigest())
    assert not marker.exists()


def test_prepared_validator_must_match_fixed_fixture(monkeypatch):
    folder = ARCHIVE / "native-duplex-v1"
    monkeypatch.syspath_prepend(str(folder))
    speaker = import_module("verify_speaker_auth")

    patch = (folder / "speaker-auth.patch").read_text()
    function = patch.split("+def validate_eva_transport", 1)[1].split("\n+\n", 1)[0]
    source = (
        'CONF_AUTO_PROVISION = "auto_provision"\n'
        'CONF_EVA_PCM_PROTOCOL = "eva_pcm_protocol"\n'
        'CONF_EVA_CREDENTIAL = "eva_credential"\n'
        'CONF_EVA_SERVER_CA = "eva_server_ca"\n'
        "def validate_eva_transport" + function.replace("\n+", "\n")
    )
    speaker.verify_validator(source)
    with pytest.raises(ValueError, match="validator"):
        speaker.verify_validator(source.replace('"wss"', '"ws"'))
    with pytest.raises(ValueError, match="constant"):
        speaker.verify_validator(source.replace('"eva_credential"', '"something_else"'))


def test_research_profile_refuses_unreviewed_module(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "development/tools/voice/profiling"))
    research_profile = import_module("research_profile")

    monkeypatch.delenv("EVA_RESEARCH_PROBE_SHA256", raising=False)
    with pytest.raises(RuntimeError, match="EVA_RESEARCH_PROBE_SHA256"):
        research_profile.profile()
    source = tmp_path / "original_probe.py"
    source.write_text("raise AssertionError('unreviewed probe must not run')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("EVA_RESEARCH_PROBE_SHA256", hashlib.sha256(source.read_bytes()).hexdigest())
    with pytest.raises(RuntimeError, match="pinned"):
        research_profile.profile()

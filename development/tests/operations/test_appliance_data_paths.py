from pathlib import Path
import stat
import tomllib

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from eva.adapters.api import dashboard_cortex
from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.application.holostage import HoloStageManager
from eva.application.home_proprioception import PreLlmCredentialVault
from eva.bootstrap import appliance_wizard_cli
from eva.data_paths import (
    appliance_state_candidates, core_model_provider_dir, model_provider_dir,
    runtime_data_dir, subscription_state_file, wizard_codex_auth_file, wizard_workspace,
)
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.mcp_plugins.vault_transports import VaultTransportsMixin


@pytest.fixture(autouse=True)
def untargeted_paths(monkeypatch):
    for key in ("EVA_DATA_DIR", "EVA_RUNTIME_ROOT", "EVA_MODEL_PROVIDER_DIRECTORY", "EVA_HOME_ASSISTANT_URL",
                "EVA_SUBSCRIPTION_STATE_FILE", "EVA_SUBSCRIPTION_LLM_STATE_FILE", "EVA_CAMERA_SNAPSHOT_DIR"):
        monkeypatch.delenv(key, raising=False)


def test_existing_defaults_and_patch_pin_are_preserved():
    assert runtime_data_dir() == Path("/var/lib/eva2-local")
    assert wizard_workspace() == Path("/var/lib/eva2-appliance")
    assert core_model_provider_dir() == Path("/var/lib/eva/work/model-providers")
    assert model_provider_dir() == Path("/var/lib/eva2-local/work/model-providers")
    assert wizard_codex_auth_file(runtime_data_dir()) == Path.home() / ".codex" / "auth.json"
    repo_root = Path(__file__).resolve().parents[3]
    meta = tomllib.loads((repo_root / "pyproject.toml").read_text())
    assert meta["project"]["requires-python"] == ">=3.12"
    assert meta["tool"]["eva2"]["target-python"] == "3.12.16"


@pytest.mark.parametrize("value", ["not-absolute", "/", "/tmp/.."])
def test_unsafe_root_fails_closed(monkeypatch, value):
    monkeypatch.setenv("EVA_DATA_DIR", value)
    with pytest.raises(ValueError, match="EVA_DATA_DIR"):
        runtime_data_dir()


def test_standalone_wizard_boot_uses_chosen_volume_and_keeps_cli_overrides(tmp_path, monkeypatch, capsys):
    data = tmp_path / "new-volume"
    monkeypatch.setenv("EVA_DATA_DIR", str(data))
    seen: list[ApplianceSetupService] = []

    def fixture_setup(**kwargs):
        service = ApplianceSetupService(**kwargs, dry_run_apply=True, http_get_json=lambda _url: (0, None))
        seen.append(service)
        return service

    monkeypatch.setattr(appliance_wizard_cli, "ApplianceSetupService", fixture_setup)
    assert appliance_wizard_cli.main(["--print-pairing-link"]) == 0
    assert "http://127.0.0.1:8765/pair#" in capsys.readouterr().out
    assert (data / "wizard" / "pairing-link.private.txt").exists()
    assert seen[-1].codex_auth_file == data / "private" / "codex" / "auth.json"
    client = TestClient(create_appliance_wizard_app(seen[-1]), client=("127.0.0.1", 50000))
    assert client.get("/pair").status_code == 200
    assert client.get("/herstel").status_code == 200

    def host_command_forbidden(*_args, **_kwargs):
        pytest.fail("Isolated Wizard attempted to control a host service")

    from eva.operations import appliance_setup
    monkeypatch.setattr(appliance_setup.time, "sleep", lambda _seconds: None)
    (data / "runtime.env").write_text("EVA_IDENTITY_NAME=Fixture\n")
    seen[-1].dry_run_apply = False
    monkeypatch.setattr(seen[-1], "_run", host_command_forbidden)
    seen[-1]._boot_self_heal_services(True)

    override = tmp_path / "operator-workspace"
    runtime = tmp_path / "operator-runtime"
    codex = tmp_path / "operator-config" / "auth.json"
    args = ["--workspace", str(override), "--runtime-root", str(runtime), "--codex-auth-file", str(codex)]
    assert appliance_wizard_cli.main(args + ["--print-pairing-link"]) == 0
    assert seen[-1].runtime_root == runtime
    assert seen[-1].workspace == override
    assert seen[-1].codex_auth_file == codex


def test_isolated_default_components_never_use_sibling_installation(tmp_path, monkeypatch):
    data = tmp_path / "portable"
    monkeypatch.setenv("EVA_DATA_DIR", str(data))
    sibling = tmp_path / "eva2-appliance" / "appliance-state.json"
    sibling.parent.mkdir()
    sibling.write_text('{"modules":{"smart_home":{"url":"http://different-install.invalid"}}}')
    state = data / "wizard" / "appliance-state.json"
    assert appliance_state_candidates(data) == (state,)
    assert core_model_provider_dir() == model_provider_dir() == data / "work" / "model-providers"
    assert HoloStageManager().directory == core_model_provider_dir()
    assert PreLlmCredentialVault().directory == core_model_provider_dir()
    assert CameraSnapshotRingBuffer().directory == model_provider_dir() / "camera-snapshots"

    transport = VaultTransportsMixin()
    transport.runtime_root = data  # No credentials are configured: this never makes an HTTP request.
    assert "different-install" not in str(transport._exec_home_assistant_direct("request", {}))
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text('{"modules":{"smart_home":{"url":"http://correct-install.invalid"}}}')
    assert transport._exec_home_assistant_direct("request", {})["base_url"] == "http://correct-install.invalid"

    provider = tmp_path / "operator-provider-override"
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(provider))
    assert model_provider_dir() == core_model_provider_dir() == provider
    assert subscription_state_file() == provider / "subscription-llm-state.json"


def test_subscription_write_is_private_and_never_uses_tmp_fallback(tmp_path, monkeypatch):
    data = tmp_path / "isolated"
    monkeypatch.setenv("EVA_DATA_DIR", str(data))
    saved = dashboard_cortex._save_subscription_state("openai_codex", True)
    path = data / "work/model-providers/subscription-llm-state.json"
    assert path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert dashboard_cortex._load_subscription_state() == saved

    def disk_full(_path, _raw):
        raise OSError("fixture disk full")

    monkeypatch.setattr(dashboard_cortex, "atomic_write_private", disk_full)
    with pytest.raises(HTTPException) as unavailable:
        dashboard_cortex._save_subscription_state("gemini_argon", False)
    assert unavailable.value.status_code == 503
    assert dashboard_cortex._load_subscription_state() == saved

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


def test_cortex_static_html_and_zero_cost_default_failover(tmp_path, monkeypatch):
    assert "Eva — Living Entity Cortex" in dashboard_cortex.CORTEX_HTML
    assert "RK4" not in dashboard_cortex.CORTEX_HTML
    assert "dx/dt" not in dashboard_cortex.CORTEX_HTML
    assert "τ_gem" not in dashboard_cortex.CORTEX_HTML

    monkeypatch.setenv("EVA_SUBSCRIPTION_STATE_FILE", str(tmp_path / "missing-sub-state.json"))
    default_state = dashboard_cortex._load_subscription_state()
    assert default_state["selected_provider"] == "openai_codex"
    assert default_state["auto_fallback"] is False

    def host_disk_full(_path, _raw):
        raise OSError("host disk full")

    monkeypatch.setattr(dashboard_cortex, "atomic_write_private_blob", host_disk_full)
    with pytest.raises(HTTPException) as host_err:
        dashboard_cortex._save_subscription_state("openai_codex", False)
    assert host_err.value.status_code == 503

    # Host subscription_state_file must never fall back to world-readable /tmp/
    monkeypatch.delenv("EVA_SUBSCRIPTION_STATE_FILE", raising=False)
    monkeypatch.delenv("EVA_DATA_DIR", raising=False)
    assert not str(subscription_state_file()).startswith("/tmp/")

    # IdentityPackLifecycleError in isolated mode also maps cleanly to HTTP 503
    from eva.operations.installer_identity_storage import IdentityPackLifecycleError

    iso = tmp_path / "iso-503"
    monkeypatch.setenv("EVA_DATA_DIR", str(iso))
    monkeypatch.setattr(
        dashboard_cortex,
        "atomic_write_private",
        lambda _p, _r: (_ for _ in ()).throw(IdentityPackLifecycleError("private file mismatch")),
    )
    with pytest.raises(HTTPException) as id_err:
        dashboard_cortex._save_subscription_state("openai_codex", False)
    assert id_err.value.status_code == 503


def test_cortex_cloud_provider_select_and_activate_preserve_zero_cost_fallback(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.operations.model_provider_settings import ModelProviderSettings

    iso = tmp_path / "iso-cortex"
    monkeypatch.setenv("EVA_DATA_DIR", str(iso))
    mp_dir = iso / "work" / "model-providers"
    settings = ModelProviderSettings(mp_dir)
    claude_id = settings.configure(
        kind="anthropic",
        label="Anthropic Claude Cloud",
        model="claude-sonnet-4-5",
        endpoint="https://api.anthropic.com",
        api_key="synthetic-anthropic-key",
    )
    settings.record_check(claude_id, ready=True, usage=None)

    class FakeControl:
        def __init__(self, s: ModelProviderSettings) -> None:
            self.settings = s

        def check(self, cid: str) -> dict:
            self.settings.record_check(cid, ready=True, usage=None)
            return {"connections": [{"id": cid, "check_state": "ready"}]}

    class FakeRuntime:
        _optional_model_providers = FakeControl(settings)

    app = FastAPI()
    dashboard_cortex.install_dashboard_cortex(app, access=DashboardAccess(None), runtime=FakeRuntime())
    client = TestClient(app)

    sel_res = client.post(
        "/internal/v1/dashboard/cortex/cloud-provider",
        json={"action": "select", "connection_id": claude_id},
    )
    assert sel_res.status_code == 200
    assert sel_res.json()["subscriptions"]["selected_provider"] == "claude_subscription"
    assert sel_res.json()["subscriptions"]["auto_fallback"] is False

    act_res = client.post(
        "/internal/v1/dashboard/cortex/cloud-provider",
        json={
            "action": "configure_and_activate",
            "kind": "gemini",
            "label": "Google Gemini Cloud",
            "model": "gemini-2.5-pro",
            "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai",
            "api_key": "synthetic-gemini-key",
            "connection_id": "",
        },
    )
    assert act_res.status_code == 200
    assert act_res.json()["subscriptions"]["selected_provider"] == "gemini_argon"
    assert act_res.json()["subscriptions"]["auto_fallback"] is False


def test_private_state_distinguishes_optional_and_required_sync(tmp_path, monkeypatch):
    from eva.operations import private_file_owner as files

    def disk_error(fd):
        raise OSError("sync failed")

    path = tmp_path / "cache" / "state"
    monkeypatch.setattr(files.os, "fsync", disk_error)
    files.write_private_state(path, b"cached")
    with pytest.raises(OSError, match="sync failed"):
        files.replace_private_bytes(path, b"partial", sync="required")
    assert path.read_bytes() == b"cached"
    assert list(path.parent.iterdir()) == [path]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    alias = path.with_name("link")
    alias.symlink_to(path)
    with pytest.raises(PermissionError):
        files.write_private_state(alias, b"changed")
    assert path.read_bytes() == b"cached"

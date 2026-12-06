from pathlib import Path
import os

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
import pytest
import yaml

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.bootstrap import compose_appliance as compose
from eva.bootstrap.compose_database_role import runtime_password
from eva.operations import migration_admission


def test_preparation_preserves_scoped_secrets_and_rejects_lost_identity(tmp_path: Path, monkeypatch):
    core, wizard, pg = tmp_path / "core", tmp_path / "wizard", tmp_path / "db/password"
    admin = tmp_path / "schema-admin"
    monkeypatch.setattr(compose, "_POSTGRES_UID", os.getuid())
    # The actual Compose smoke test exercises root-to-runtime ownership.
    monkeypatch.setattr(compose.os, "chown", lambda *_args: None)
    if os.getuid() not in {0, 10001}:
        original = compose._private_file
        monkeypatch.setattr(compose, "_private_file", lambda path, **_kwargs: original(path, owner=os.getuid()))
    compose.prepare_layout(core, wizard, pg, admin, "a" * 64)
    paths = (pg, core / "private/compose-instance.json", core / "secrets/dashboard-token",
             wizard / "secrets/dashboard-token", core / "private/runtime-budget.json",
             admin / "database-dsn", admin / "runtime-dsn")
    before = [path.read_bytes() for path in paths]
    assert before[2] == before[3]
    assert len({*before}) == len(before) - 1
    dsn_path = core / "secrets/database-dsn"
    assert not (wizard / "secrets/database-dsn").exists() and not dsn_path.exists()
    assert len(runtime_password(before[-1])) == 64
    with pytest.raises(ValueError, match="restricted Compose login"):
        runtime_password(before[-2])
    # Simulate the matching older volume until schema has verified the new role.
    dsn_path.write_bytes(before[-2])
    dsn_path.chmod(0o600)
    compose.prepare_layout(core, wizard, pg, admin, "b" * 64)
    assert dsn_path.read_bytes() == before[-2]
    dsn_path.write_bytes(before[-1])
    compose.prepare_layout(core, wizard, pg, admin, "b" * 64)
    assert [path.read_bytes() for path in paths] == before
    with pytest.raises(ValueError, match="matching Compose schema-admin volume"):
        compose.prepare_layout(core, wizard, pg, tmp_path / "unknown-admin", "c" * 64)
    assert dsn_path.read_bytes() == before[-1]
    paths[1].unlink()
    with pytest.raises(ValueError, match="installation identity"):
        compose.prepare_layout(core, wizard, pg, admin, "b" * 64)


def test_managed_wizard_recovery_does_not_run_host_maintenance(tmp_path: Path, monkeypatch):
    root = tmp_path / "wizard"
    monkeypatch.setenv("EVA_DATA_DIR", str(root))
    service = compose.ComposeWizard(
        workspace=root / "wizard", runtime_root=root, repo_root=tmp_path,
        core_base_url="http://fixture-offline.invalid:44710",
        command_runner=compose._no_host_command, dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    client = TestClient(create_appliance_wizard_app(service), client=("127.0.0.1", 50000))
    assert client.get("/pair").status_code == 200 and client.get("/herstel").status_code == 200
    assert client.post("/internal/v1/appliance/pair", json={"code": service.initial_pairing_code()}).status_code == 204
    for action in (service.apply_installation, service.apply_appliance_update, service.restart_appliance_services):
        with pytest.raises(compose.ApplianceSetupError, match="Docker Compose") as rejected:
            action()
        assert rejected.value.status_code == 409
    assert service.check_appliance_update()["available"] is False
    assert compose._no_host_command(["systemctl", "restart", "fixture"]).returncode != 0


def test_container_boundary_and_dependencies():
    repo = Path(__file__).resolve().parents[3]
    config = yaml.safe_load((repo / "compose.yaml").read_text())
    services = config["services"]
    assert set(services["wizard"]["depends_on"]) == {"prepare"}
    assert services["prepare"]["network_mode"] == "none"
    assert "ports" not in services["postgres"] and "ports" not in services["core"]
    assert services["wizard"]["ports"][0].startswith("127.0.0.1:")
    assert not any(service.get("privileged") or service.get("network_mode") == "host"
                   for service in services.values())
    mounts = [mount for service in services.values() for mount in service.get("volumes", [])]
    assert not any("docker.sock" in mount or "systemd" in mount or mount.startswith("/") for mount in mounts)
    assert set(services["wizard"]["networks"]).isdisjoint(services["postgres"]["networks"])
    assert services["wizard"]["volumes"] == ["wizard-data:/var/lib/eva-wizard"]
    assert services["core"]["volumes"] == ["core-data:/var/lib/eva"]
    assert "schema-admin:/run/eva-schema-admin:ro" in services["schema"]["volumes"]


def test_installation_can_load_the_sealed_migration_chain():
    repo = Path(__file__).resolve().parents[3]
    migration = ScriptDirectory.from_config(Config(str(repo / "deploy/alembic.ini")))
    assert migration.get_current_head() == "4e_0012_conversation_source_lock"
    assert "4d_0003_core_continuity" in {revision.revision for revision in migration.walk_revisions()}


@pytest.mark.parametrize("invalid", [True, -1, "0"])
def test_empty_catalog_probe_keeps_exact_integer_boundary(invalid):
    counts: dict[str, object] = {
        "tenants_row_count": 0, "installations_row_count": 0,
        "episodes_row_count": 0, "episode_events_row_count": 0,
    }
    assert sum(migration_admission._validate_counts(counts).values()) == 0
    counts["tenants_row_count"] = invalid
    with pytest.raises(migration_admission.InitialCatalogAdmissionError):
        migration_admission._validate_counts(counts)

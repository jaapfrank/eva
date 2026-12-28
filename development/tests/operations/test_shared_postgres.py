from pathlib import Path

import pytest
import yaml

from eva.operations.appliance_setup import ApplianceSetupService


def compose(root):
    service = ApplianceSetupService(
        workspace=root / "work",
        runtime_root=root,
        repo_root=Path(__file__).resolve().parents[3],
        codex_auth_file=root / "auth.json",
        dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    return service._compose_yaml(
        {"hardware": {"tier": "performance"}, "profile": {}},
        "amd64",
    )


def test_switch_requires_verified_pair_and_never_renders_secrets(tmp_path: Path):
    original = compose(tmp_path)
    assert "/home/hindsight/.pg0" in original
    marker = tmp_path / "shared-postgres-18"
    secret = tmp_path / "secrets" / "hindsight-database-url"
    secret.parent.mkdir(exist_ok=True)
    marker.write_text("eva2-local-pg18\n")
    with pytest.raises(ValueError):
        compose(tmp_path)
    password = "e8" * 32
    secret.write_text(f"postgresql://hindsight:{password}@postgres:5432/hindsight\n")
    secret.chmod(0o600)
    older = yaml.safe_load(compose(tmp_path))
    assert older["services"]["postgres"]["image"] == "eva-postgres:18.7-vector0.8.5"
    marker.write_text("eva2-local-pg18 vector=invalid\n")
    with pytest.raises(ValueError):
        compose(tmp_path)
    marker.write_text("eva2-local-pg18 vector=1.0.0\n")
    rendered = compose(tmp_path)
    assert password not in rendered and ".pg0" not in rendered
    doc = yaml.safe_load(rendered)
    assert list(doc["volumes"]) == ["eva2-local-pg18"]
    assert doc["volumes"]["eva2-local-pg18"]["external"] is True
    services = doc["services"]
    pg, hs = services["postgres"], services["hindsight"]
    assert pg["image"] == "eva-postgres:18.7-vector1.0.0"
    assert pg["volumes"][-1] == "eva2-local-pg18:/var/lib/postgresql"
    assert hs["image"] == yaml.safe_load(original)["services"]["hindsight"]["image"]
    assert hs["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert hs["volumes"][-1].endswith(":/run/secrets/hindsight_url:ro")
    assert "exec hindsight-api" in hs["command"][-1]
    (tmp_path / "docker-compose.appliance.yml").write_text(rendered)
    marker.write_text("eva2-local-pg18\n")
    with pytest.raises(ValueError, match="stale"):
        compose(tmp_path)
    marker.write_text("eva2-local-pg18 vector=1.0.0\n")
    secret.chmod(0o644)
    with pytest.raises(ValueError):
        compose(tmp_path)
    secret.unlink()
    marker.unlink()
    with pytest.raises(ValueError):
        compose(tmp_path)

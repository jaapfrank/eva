"""Persistent storage and gateway isolation for the deployed workspace."""
from pathlib import Path

import yaml


def test_workspace_storage_and_credentials_are_independent_of_core_slots():
    manifest = Path(__file__).resolve().parents[3] / "deploy/living-core/workspace-provider.compose.yml"
    graph = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    assert set(graph["services"]) == {"gateway", "filesystem"}
    assert len(graph["volumes"]) == 4
    for volume in graph["volumes"].values():
        assert volume["external"] is True and "slot" not in volume["name"]
    credential_volumes = []
    for service in graph["services"].values():
        assert "ports" not in service and "network_mode" not in service
        assert service["read_only"] is True and service["user"] == "10001:10001"
        assert service["cap_drop"] == ["ALL"] and service["pull_policy"] == "never"
        mounts = [v for v in service["volumes"] if v["target"] == "/run/secrets"]
        assert len(mounts) == 1 and mounts[0]["read_only"] is True
        credential_volumes.append(mounts[0]["source"])
    assert len(set(credential_volumes)) == 2
    assert graph["services"]["gateway"]["environment"]["DATABASE_URL"] == "sqlite:////data/contextforge.db"
    assert not any("TOKEN" in key and not key.endswith("_FILE") for s in graph["services"].values() for key in s.get("environment", {}))

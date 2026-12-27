"""Reload may rebuild the connector catalog, never the owner's decision."""

import json
from pathlib import Path

import pytest

from eva.operations.mcp_plugins.common import ensure_gateway_runtime_files


def provision(root: Path, version: int = 1) -> Path:
    env = ensure_gateway_runtime_files(
        runtime_root=root, tenant_id="test-tenant", installation_id="test-install",
        owner_principal_id="aaaabbbb-cccc-4ddd-8eee-ffff00000000",
        catalog_builder=lambda: {"version": version},
    )
    return Path(env["EVA_MCP_AUTONOMY_MANDATE_FILE"])


@pytest.mark.parametrize("enabled", [False, True])
def test_reload_refreshes_only_catalog(tmp_path, enabled):
    path = provision(tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600
    mandate = json.loads(path.read_bytes())
    assert mandate["enabled"] is True and mandate["public_https"] is True
    mandate.update(enabled=enabled, public_https=False, local_networks=[])
    original = json.dumps(mandate, indent=2).encode()
    path.write_bytes(original)
    inode = path.stat().st_ino
    assert provision(tmp_path, 2) == path
    assert json.loads(path.with_name("mcp-gateway-catalog.json").read_bytes()) == {"version": 2}
    assert path.read_bytes() == original and path.stat().st_ino == inode


@pytest.mark.parametrize("problem", [
    "contract", "owner_principal_id", "tenant_id", "installation_id",
    "invalid", "missing", "symlink", "enabled", "empty",
])
def test_reload_rejects_uncertain_scope_without_replacement(tmp_path, problem):
    path = provision(tmp_path)
    if problem in ("missing", "symlink"):
        path.unlink()
        if problem == "symlink":
            path.symlink_to(tmp_path / "absent")
    elif problem == "invalid":
        path.write_bytes(b"{")
    elif problem == "empty":
        path.write_bytes(b"{}")
    else:
        path.write_text(json.dumps({**json.loads(path.read_bytes()), problem: "other"}))
    original = path.read_bytes() if path.exists() else None
    with pytest.raises(RuntimeError):
        provision(tmp_path, 2)
    assert json.loads(path.with_name("mcp-gateway-catalog.json").read_bytes()) == {"version": 1}
    if original is None:
        assert not path.exists() and path.is_symlink() == (problem == "symlink")
    else:
        assert path.read_bytes() == original


def test_concurrent_owner_disable_wins_initial_creation(tmp_path, monkeypatch):
    from eva.operations.mcp_plugins import gateway_mandate

    original = gateway_mandate.write_private_once

    def disable(path, raw):
        original(path, json.dumps({**json.loads(raw), "enabled": False}).encode())
        return original(path, raw)

    monkeypatch.setattr(gateway_mandate, "write_private_once", disable)
    with pytest.raises(RuntimeError):
        provision(tmp_path)
    monkeypatch.setattr(gateway_mandate, "write_private_once", original)
    assert json.loads(provision(tmp_path).read_bytes())["enabled"] is False


def test_catalog_from_update_does_not_prevent_first_install(tmp_path):
    catalog = tmp_path / "private/mcp-gateway-catalog.json"
    catalog.parent.mkdir(mode=0o700)
    catalog.write_bytes(b"{}")
    catalog.chmod(0o600)
    assert json.loads(provision(tmp_path).read_bytes())["enabled"] is True


@pytest.mark.parametrize("marker", [
    "runtime.env", "secrets/mcp-gateway-token", "secrets/mcp-registration-token",
    "private/initiative-mandate.json",
])
def test_partial_restore_never_issues_a_new_grant(tmp_path, marker):
    path = tmp_path / marker
    path.parent.mkdir(exist_ok=True, mode=0o700)
    path.write_bytes(b"existing")
    with pytest.raises(RuntimeError):
        provision(tmp_path)
    assert path.read_bytes() == b"existing"
    assert not (tmp_path / "private/mcp-owner-mandate.json").exists()


@pytest.mark.parametrize("field", ["public_https", "local_networks", "issued_at"])
def test_incomplete_mandate_cannot_refresh_catalog(tmp_path, field):
    path = provision(tmp_path)
    payload = json.loads(path.read_bytes())
    del payload[field]
    original = json.dumps(payload).encode()
    path.write_bytes(original)
    with pytest.raises(RuntimeError):
        provision(tmp_path, 2)
    assert path.read_bytes() == original
    assert json.loads(path.with_name("mcp-gateway-catalog.json").read_bytes()) == {"version": 1}


def test_ambiguous_decision_cannot_refresh_catalog(tmp_path):
    path = provision(tmp_path)
    original = b'{"enabled":false,' + path.read_bytes()[1:]
    path.write_bytes(original)
    with pytest.raises(RuntimeError):
        provision(tmp_path, 2)
    assert path.read_bytes() == original

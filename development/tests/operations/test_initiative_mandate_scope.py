"""Installer to native initiative authority, offline, using disposable files."""

import json
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import create_engine

from eva.adapters.postgres.initiative_execution import InitiativeMandateDenied
from eva.adapters.postgres.operational_timeline import TimelineScope
from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
from eva.bootstrap.native_initiative_work import configured_initiative_authority
from eva.operations.mcp_plugins.common import ensure_gateway_runtime_files


def provision(tmp_path, monkeypatch):
    owner = UUID("aaaabbbb-cccc-4ddd-8eee-ffff00000000")
    ids = dict(tenant_id="test-tenant", installation_id="test-install")
    env = ensure_gateway_runtime_files(runtime_root=tmp_path, **ids, owner_principal_id=str(owner),
                                       catalog_builder=lambda: {})
    path = Path(env["EVA_INITIATIVE_MANDATE_FILE"])
    monkeypatch.setenv("EVA_INITIATIVE_MANDATE_FILE", str(path))
    engine = create_engine("postgresql+psycopg://", creator=lambda: pytest.fail("No database access"))
    store = PostgresOwnerInitiatives(engine, **ids, owner=owner, binding=UUID(int=1),
                                     authority_scope=TimelineScope(UUID(int=2), UUID(int=3)))
    return path, configured_initiative_authority(store)


def test_new_mandate_matches_canonical_owner_scope_without_granting_tools(tmp_path, monkeypatch):
    path, authority = provision(tmp_path, monkeypatch)
    policy = authority._read()
    assert policy["capabilities"] == [] and "digital_work" not in policy
    assert policy["tenant_scope"] == str(authority.owner._scope.tenant_id)
    assert policy["installation_scope"] == str(authority.owner._scope.installation_id)
    assert policy["private_contact"]["owner_principal_id"] == str(authority.owner._owner)
    original = path.read_bytes()
    provision(tmp_path, monkeypatch)
    assert path.read_bytes() == original


@pytest.mark.parametrize("variant", ["legacy", "revoked", "other_owner", "malformed"])
def test_reload_never_migrates_or_reenables_an_existing_mandate(tmp_path, monkeypatch, variant):
    path, authority = provision(tmp_path, monkeypatch)
    policy = authority._read()
    if variant == "legacy":
        policy.update(tenant_scope="test-tenant", installation_scope="test-install")
    elif variant == "revoked":
        policy.update(enabled=False)
    elif variant == "other_owner":
        policy.update(owner_principal_id="someone-else")
    original = b"{" if variant == "malformed" else json.dumps(policy).encode()
    path.write_bytes(original)
    provision(tmp_path, monkeypatch)
    assert path.read_bytes() == original
    if variant == "revoked":
        assert not authority._read()["enabled"]
    else:
        with pytest.raises(InitiativeMandateDenied):
            authority._read()

"""Opt-in public API check with a disposable owner, registry and database."""
import json
import os
import subprocess
from unittest.mock import Mock

import pytest

from eva.application.conversation import ConversationTurn
from eva.bootstrap.public_connectors import bind_connector_authority
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
from eva.operations.mcp_plugins import vault_public
from eva.operations.mcp_plugins.common import write_private_json
from eva.providers.mcp_owner_authority import McpOwnerAuthority
from tests.operations.test_vault_public import call
from tests.postgres.test_operational_timeline import timeline_engine  # noqa: F401


@pytest.mark.skipif(os.environ.get("EVA_TEST_PUBLIC_GITHUB") != "1", reason="explicit public HTTPS test only")
def test_read_public_file_metadata_verify_locally_and_revoke(timeline_engine, private_tmp_path, monkeypatch):
    # Compare against a separately fetched public Git tree, without using API
    # values as command arguments. Refresh origin/main before opting in.
    blob = "origin/main:LICENSE"
    sha = subprocess.check_output(["git", "rev-parse", blob], text=True).strip()
    size = int(subprocess.check_output(["git", "cat-file", "-s", blob], text=True))
    expected = {"name": "LICENSE", "sha": sha, "size": size}
    path = private_tmp_path / "private/mcp-owner-mandate.json"
    write_private_json(path, {
        "contract": "OwnerConnectorMandate/v1", "mandate_id": "public-check",
        "tenant_id": "public-check", "installation_id": "test", "owner_principal_id": "owner",
        "issued_at": "2020-01-01T00:00:00Z", "authorization_source": "disposable test owner",
        "enabled": True, "public_https": True, "local_networks": [],
    })
    monkeypatch.setenv("EVA_MCP_AUTONOMY_MANDATE_FILE", str(path))

    def reopen():
        hub = UniversalIntegrationHub(private_tmp_path)
        bind_connector_authority(hub, timeline_engine)
        return hub

    sid = "public_repository"
    query = {"query": {"ref": "main"}}
    spec = {**query, "url": "https://api.github.com/repos/jaapfrank/eva/contents/LICENSE",
            "expect_keys": list(expected)}
    first = reopen()
    assert call(first, "list_public", {}, sid)["services"] == []
    result = call(first, "connect_public", spec, sid)
    assert result["status"] == "verified"
    assert result["data"] == expected
    assert sha not in first.services_file.read_text()
    assert json.loads(first.services_file.read_bytes())["services"][sid]["auth_mode"] == "public_get"
    assert call(reopen(), "request", query, sid)["data"] == expected
    owner = ConversationTurn.private("public-check", "test", "owner", "private-owner", "stop",
                                     "Stop", "2026-09-09T12:00:00Z")
    McpOwnerAuthority(timeline_engine, str(path)).stop(owner)
    wire = Mock(side_effect=AssertionError("network after revocation"))
    monkeypatch.setattr(vault_public, "_PublicConnection", wire)
    denied = call(reopen(), "request", query, sid)
    wire.assert_not_called()
    assert denied["status"] == "public_access_denied" and "data" not in denied

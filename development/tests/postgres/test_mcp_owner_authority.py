import json
from pathlib import Path

import pytest

from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.providers.mcp_owner_authority import McpOwnerAuthority
from tests.postgres.test_operational_timeline import timeline_engine  # noqa: F401


def test_owner_mandate_admits_unknown_invocation_and_stop_survives_restart(timeline_engine, private_tmp_path: Path):
    path = private_tmp_path / "mandate.json"
    mandate = {"contract": "OwnerConnectorMandate/v1", "mandate_id": "test-owner-mandate",
               "tenant_id": "mandate-test", "installation_id": "home", "owner_principal_id": "owner",
               "issued_at": "2020-01-01T00:00:00Z", "authorization_source": "explicit fixture owner grant",
               "enabled": True, "public_https": True, "local_networks": ["10.0.20.0/24"]}
    path.write_text(json.dumps(mandate)); path.chmod(0o600)
    owner = ConversationTurn.private("mandate-test", "home", "owner", "private-owner", "source-1",
                                     "Connect and use this service.", "2026-09-09T12:00:00Z")
    authority = McpOwnerAuthority(timeline_engine, str(path))
    assert authority.status(owner)["active"]
    authority.authorize_endpoint(owner, "https://1.1.1.1/mcp")
    authority.authorize_endpoint(owner, "http://10.0.20.74/mcp")
    for endpoint in ("http://1.1.1.1/mcp", "http://127.0.0.1/mcp", "http://172.30.0.2/mcp"):
        with pytest.raises(ConversationConflict, match="outside"):
            authority.authorize_endpoint(owner, endpoint)
    with pytest.raises(ConversationConflict, match="another owner"):
        authority.status(ConversationTurn.private("mandate-test", "home", "other", "private-other",
                          "other-source", "Connect this service.", owner.occurred_at))
    # Neither provider names nor readOnlyHint are an authorization classifier.
    row = {"name": "new_service_arbitrary_operation", "description": "Unknown operation",
           "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
           "enabled": True, "reachable": True, "deprecated": False, "integrationType": "MCP",
           "requestType": "STREAMABLEHTTP", "visibility": "private", "annotations": {"readOnlyHint": True}}
    catalog = authority.admit_catalog(owner, "https://1.1.1.1/mcp", [row], {"documentation_url": "https://1.1.1.1/docs"})
    assert catalog["tools"][0]["operation_kind"] == "invoke"
    assert catalog["tools"][0]["proof_bindings"] == []
    path.write_text(json.dumps({**mandate, "enabled": False}))
    assert not authority.status(owner)["active"] and not authority.status(owner)["revoked"]
    authority.stop(owner)
    path.write_text(json.dumps(mandate))
    restarted = McpOwnerAuthority(timeline_engine, str(path))
    assert not restarted.status(owner)["active"]
    with pytest.raises(ConversationConflict, match="stopped"):
        restarted.authorize_current(phase="execute", operation_kind="invoke")
    restarted.authorize_current(phase="observe", operation_kind="invoke")
    with pytest.raises(ConversationConflict, match="stopped"):
        restarted.authorize_current(phase="observe", operation_kind="read")
    assert not restarted.stop(owner)["active"]
    assert len(restarted._timeline.events(restarted._thread_id)) == 2


def test_managed_endpoint_is_exact_owner_bound_and_cannot_revive_stopped_mandate(
    timeline_engine, private_tmp_path: Path, monkeypatch,
):
    import socket

    mandate_file = private_tmp_path / "mandate.json"
    managed_file = private_tmp_path / "managed-endpoints.json"
    mandate = {
        "contract": "OwnerConnectorMandate/v1", "mandate_id": "managed-endpoint-test",
        "tenant_id": "managed-test", "installation_id": "home", "owner_principal_id": "owner",
        "issued_at": "2020-01-01T00:00:00Z", "authorization_source": "explicit fixture owner grant",
        "enabled": True, "public_https": True, "local_networks": ["10.0.20.0/24"],
    }
    original = json.dumps(mandate).encode()
    mandate_file.write_bytes(original)
    mandate_file.chmod(0o600)
    owner = ConversationTurn.private(
        "managed-test", "home", "owner", "private-owner", "managed-source",
        "Use my installed service.", "2026-09-09T12:00:00Z",
    )
    authority = McpOwnerAuthority(timeline_engine, str(mandate_file))
    original_configuration = authority.configuration_sha256
    endpoint = "http://installed-service:8931/mcp"
    addresses = ["192.168.0.2"]
    resolutions = []

    def resolve(host, port, **kwargs):
        resolutions.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(ConversationConflict, match="outside"):
        authority.authorize_endpoint(owner, endpoint)
    managed = {
        "contract": "EvaManagedConnectorEndpoints/v1",
        "tenant_id": mandate["tenant_id"], "installation_id": mandate["installation_id"],
        "owner_principal_id": mandate["owner_principal_id"],
        "mandate_configuration_sha256": original_configuration,
        "endpoints": [{"endpoint": endpoint, "resolved_ip": "192.168.0.2"}],
    }
    managed_file.write_text(json.dumps(managed))
    managed_file.chmod(0o600)
    installed = McpOwnerAuthority(timeline_engine, str(mandate_file), str(managed_file))
    installed.authorize_endpoint(owner, endpoint)
    assert installed.configuration_sha256 == original_configuration
    assert len(installed._timeline.events(installed._thread_id)) == 1
    # The exact URL cannot grant another path, hostname, port, or Docker address.
    for other in (endpoint + "/other", endpoint.replace("8931", "8932"),
                  endpoint.replace("installed-service", "another-service")):
        with pytest.raises(ConversationConflict, match="outside"):
            installed.authorize_endpoint(owner, other)
    for resolved in (["192.168.0.3"], ["192.168.0.2", "192.168.0.3"], ["1.1.1.1"]):
        addresses[:] = resolved
        with pytest.raises(ConversationConflict, match="address differs"):
            installed.authorize_endpoint(owner, endpoint)
    addresses[:] = ["192.168.0.2"]
    for field in ("tenant_id", "installation_id", "owner_principal_id", "mandate_configuration_sha256"):
        managed_file.write_text(json.dumps({**managed, field: "another-scope"}))
        with pytest.raises(ConversationConflict, match="bind the owner mandate"):
            McpOwnerAuthority(timeline_engine, str(mandate_file), str(managed_file))
    managed_file.write_text(json.dumps(managed))
    installed.stop(owner)
    restarted = McpOwnerAuthority(timeline_engine, str(mandate_file), str(managed_file))
    resolutions.clear()
    with pytest.raises(ConversationConflict, match="stopped"):
        restarted.authorize_endpoint(owner, endpoint)
    assert resolutions == []  # Durable stop precedes DNS and the transport exception.
    assert restarted.status(owner)["revoked"]
    assert len(restarted._timeline.events(restarted._thread_id)) == 2
    assert mandate_file.read_bytes() == original
    assert restarted.configuration_sha256 == original_configuration


def test_pause_resume_preserves_mandate_and_rejects_stale_resume(timeline_engine, private_tmp_path):
    path = private_tmp_path / "pause-mandate.json"
    mandate = {"contract": "OwnerConnectorMandate/v1", "mandate_id": "pause-test",
               "tenant_id": "pause-test", "installation_id": "home", "owner_principal_id": "owner",
               "issued_at": "2020-01-01T00:00:00Z", "authorization_source": "fixture grant",
               "enabled": True, "public_https": True, "local_networks": []}
    original = json.dumps(mandate)
    path.write_text(original)
    path.chmod(0o600)
    owner = ConversationTurn.private("pause-test", "home", "owner", "conversation", "pause",
                                     "Pause MCP services", "2026-09-29T12:00:00Z")
    authority = McpOwnerAuthority(timeline_engine, str(path))
    initial = authority.status(owner)
    import asyncio
    from eva.application.conversation import ConversationActionCall
    from eva.providers.mcp_registration import McpRegistrationToolAdapter
    from tests.connectors.test_mcp_registration_tools import command
    adapter = McpRegistrationToolAdapter(None, None, authority, authority.owner_key,
                                         lambda source: owner)

    def control(action):
        preparation = asyncio.run(adapter.planner().prepare(owner, ConversationActionCall(
            action, "manage_connected_services", {"action": action})))
        request = command(preparation)
        assert asyncio.run(adapter.observe(request, None)).disposition == "safe_to_execute"
        dispatch = asyncio.run(adapter.execute(request))
        proof = asyncio.run(adapter.observe(request, dispatch))
        assert proof.disposition == "verified"
        return proof.evidence["observation"]

    paused = control("pause")
    assert paused["paused"] and not paused["active"]
    restarted = McpOwnerAuthority(timeline_engine, str(path))
    with pytest.raises(ConversationConflict, match="stopped"):
        restarted.authorize_current(phase="execute", operation_kind="invoke")
    restarted.authorize_current(phase="observe", operation_kind="invoke")
    adapter.authority = restarted
    resumed = control("resume")
    assert resumed["active"] and not resumed["paused"]
    restarted.authorize_current(phase="execute", operation_kind="invoke")
    restarted.pause(owner, resumed["revision"])
    with pytest.raises(ConversationConflict, match="changed since"):
        restarted.resume(owner, paused["revision"])
    path.write_text(json.dumps({**mandate, "enabled": False}))
    with pytest.raises(ConversationConflict, match="disabled"):
        restarted.resume(owner, restarted.status(owner)["revision"])
    path.write_text(original)
    restarted.stop(owner)
    with pytest.raises(ConversationConflict, match="revoked"):
        restarted.resume(owner, restarted.status(owner)["revision"])
    assert path.read_text() == original
    assert restarted.configuration_sha256 == initial["configuration_sha256"]

@pytest.mark.parametrize(("principal", "channel", "shared"), [
    ("owner", "household:guest:wall", False),
    ("guest-room-visitor", "chat", False),
    ("owner", "household:guest:wall", True),
    ("guest-room-visitor", "shared", True),
])
def test_guest_cannot_use_configured_mandate_or_local_reader(
    timeline_engine, private_tmp_path, monkeypatch, principal, channel, shared,
):
    from dataclasses import replace
    from eva.adapters.connectors.mcp_gateway import McpGatewayConfig
    from eva.adapters.connectors.mcp_registration import McpRegistrationConfig
    from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience
    from eva.providers.mcp_autonomy import McpAutonomyProviderFactory, McpAutonomySettings

    monkeypatch.delenv("EVA_DASHBOARD_PRINCIPAL_BINDING_ID", raising=False)
    path = private_tmp_path / "mandate.json"
    mandate = {"contract": "OwnerConnectorMandate/v1", "mandate_id": "test-guest-mandate",
               "tenant_id": "guest-scope", "installation_id": "home", "owner_principal_id": principal,
               "issued_at": "2020-01-01T00:00:00Z", "authorization_source": "fixture",
               "enabled": True, "public_https": True, "local_networks": ["10.0.20.0/24"]}
    path.write_text(json.dumps(mandate))
    path.chmod(0o600)
    settings = McpAutonomySettings(str(path), McpGatewayConfig("https://gateway.invalid", "fixture"),
                                   McpRegistrationConfig("https://gateway.invalid", "register"))
    routes = McpAutonomyProviderFactory.build(settings, timeline_engine).external_tools
    authority = McpOwnerAuthority(timeline_engine, str(path))
    turn = ConversationTurn.private("guest-scope", "home", principal, channel, "source",
                                    "Read the value.", "2026-09-09T12:00:00Z")
    from eva.adapters.postgres.conversation_actions import PostgresConversationActions
    actions = PostgresConversationActions(timeline_engine, external_tools=routes)

    def shared_turn(house):
        identifier = f"household:{house}:conversation:wall"
        return replace(turn, conversation_id=identifier, message_id=identifier + ":source",
            audience=MemoryAudience.household(principal_id=principal, household_id=house,
                consent_ref=HouseholdConsentReference(principal, house, "household-consent:test")))

    denied = shared_turn("guest" if principal == "owner" else "home") if shared else turn
    assert not set(actions.available_action_names(denied)).intersection({"use_connector_tool", "connect_service"})
    for check in (authority.status, authority.stop, authority.canonical_owner):
        with pytest.raises(ConversationConflict):
            check(denied)
    if principal == "owner":
        normal = shared_turn("home") if shared else replace(turn, conversation_id="wall")
        assert "use_connector_tool" in actions.available_action_names(normal)
        if not shared:
            assert authority.status(normal)["active"]
            assert "connect_service" in actions.available_action_names(normal)

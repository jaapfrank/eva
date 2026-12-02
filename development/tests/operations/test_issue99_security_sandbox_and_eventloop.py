"""Regression tests for Issue #99: visitor MemoryAudience isolation, /kluis sandbox & :44712 event-loop."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

from cryptography import x509
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.app import create_app
from eva.adapters.connectors.mcp_gateway import (
    McpGatewayArgumentBinding,
    McpGatewayConfig,
    McpGatewayToolAdapter,
    McpGatewayToolSpec,
    register_inprocess_gateway_dispatcher,
    unregister_inprocess_gateway_dispatcher,
)
from eva.adapters.model.pydantic_conversation import (
    _live_eva_profile_instructions,
    _live_hermes_working_memory_instructions,
)
from eva.application.conversation import (
    ConversationModelTiming,
    ConversationModelUsage,
    ConversationToolDescriptor,
    ConversationTurn,
    GroundedReply,
    IdentityProfile,
    LivingConversation,
)
from eva.application.memory import PresenceMemory
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.memory import MemoryRecall
from eva.operations.appliance_mcp_gateway import ApplianceMcpGatewayServer
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.installer_safety import owner_only_lock, require_owner_only_directory
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.common import write_private_json


class _StrictForbidRecallMemory:
    """Fails immediately if a guest turn ever attempts to query Hindsight/memory."""

    def __init__(self) -> None:
        self.calls = 0

    def recall_for_presence(self, _query: Any) -> PresenceMemory:
        self.calls += 1
        raise AssertionError("Guest turn must never query personal memory")


@dataclass
class _FakeGenerated:
    text: str
    provider: str
    action_call: Any
    usage: ConversationModelUsage
    timing: ConversationModelTiming
    response_mode: str = "spoken"


class _CaptureModel:
    def __init__(self) -> None:
        self.last_available_actions: tuple[str, ...] = ()
        self.last_self_context: tuple[str, ...] = ()

    def generate(
        self,
        turn: ConversationTurn,
        identity: IdentityProfile,
        memory: PresenceMemory,
        recent_messages: tuple[Any, ...] = (),
        *,
        available_actions: tuple[str, ...] = (),
        completed_action: Any = None,
        self_context: tuple[str, ...] = (),
        **_history: Any,
    ) -> _FakeGenerated:
        self.last_available_actions = available_actions
        self.last_self_context = self_context
        assert memory.recall.selected == []
        return _FakeGenerated(
            text=f"Welkom gast ({identity.name})",
            provider="test-model",
            action_call=None,
            usage=ConversationModelUsage.measured(
                model_attempts=1, tool_calls=0, input_tokens=10, output_tokens=5
            ),
            timing=ConversationModelTiming(first_content_ms=5, completed_ms=10),
        )


class _DummyActionPort:
    action_names = ("search_personal_memory", "start_digital_work")

    def pending(self, _turn: ConversationTurn) -> None:
        return None

    def available_action_names(self, _turn: ConversationTurn) -> tuple[str, ...]:
        return self.action_names

    def active_context(self, _turn: ConversationTurn) -> tuple[str, ...]:
        raise AssertionError("Guest turn must never load owner active_context")


def test_ephemeral_guest_turn_has_zero_memory_recall_zero_tools_and_zero_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mp_dir = tmp_path / "mp"
    mp_dir.mkdir(parents=True)
    (mp_dir / "hermes-working-memory.json").write_text(
        json.dumps(
            {
                "environment_and_active_jobs": ["Geheim intern project X"],
                "person_preferences": {"owner": ["Privévoorkeur eigenaar"]},
            }
        ),
        encoding="utf-8",
    )
    (mp_dir / "household-head-state.json").write_text(
        json.dumps(
            {
                "eva_profile": {
                    "persona_summary": "Warm en scherp",
                    "household_rules": ["Privécode voordeur is intern"],
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(mp_dir))

    mem_port = _StrictForbidRecallMemory()
    model_port = _CaptureModel()
    conv = LivingConversation(
        memory=mem_port,  # type: ignore[arg-type]
        model=model_port,  # type: ignore[arg-type]
        identity=IdentityProfile(
            name="Eva",
            description="Huisgenoot",
            principles=("Eerlijk",),
        ),
        actions=_DummyActionPort(),  # type: ignore[arg-type]
    )
    guest_turn = ConversationTurn.private(
        "tenant-1",
        "install-1",
        "guest-room-visitor",
        "household:guest:abc-123",
        "guest:msg-1",
        "Wat staat er in de privéagenda?",
        "2026-12-02T12:00:00Z",
    )
    reply = conv.respond(guest_turn)
    assert "Welkom gast" in reply.text
    assert mem_port.calls == 0
    assert model_port.last_available_actions == ()
    assert model_port.last_self_context == ()

    guest_mem = PresenceMemory(
        MemoryRecall(
            schema_version=1,
            contract="MemoryRecall/v1",
            recall_id="r1",
            query_purpose="conversation_reply",
            tenant_id="tenant-1",
            principal_id="guest-room-visitor",
            conversation_id="household:guest:abc-123",
            project_id=None,
            requested_valid_at="2026-12-02T12:00:00Z",
            admitted_fact_ids_sha256=canonical_sha256([]),
            selected=[],
            excluded_reasons={},
            projection_version="conversation-not-retrieved-v1",
            scope_sha256=canonical_sha256({"kind": "person", "principal_id": "guest-room-visitor"}),
            created_at="2026-12-02T12:00:00Z",
        ),
        (),
        None,
    )
    assert _live_hermes_working_memory_instructions(guest_mem) == ""
    prof_txt = _live_eva_profile_instructions(guest_mem)
    assert "Privécode voordeur" not in prof_txt
    assert "gast-/visitegrens" in prof_txt


def test_room_respond_endpoint_blocks_vault_commands_and_skips_retention() -> None:
    retained: list[Any] = []

    class _FakeRuntime:
        def health(self) -> dict[str, Any]:
            return {"status": "ok"}

        def readiness(self) -> dict[str, Any]:
            return {"ready": True, "status": "ready"}

        def build_shared_room_turn(
            self, text: str, *, audience_mode: str = "guest", member_id: str | None = None
        ) -> ConversationTurn:
            pid = "guest-room-visitor" if audience_mode == "guest" else f"household-member:{member_id or 'lid'}"
            cid = "household:guest:1" if audience_mode == "guest" else f"household:member:{member_id or 'lid'}"
            return ConversationTurn.private(
                "tenant-1", "install-1", pid, cid, "guest:m1", text.strip(), "2026-12-02T12:00:00Z"
            )

        def respond(self, turn: ConversationTurn, recent: tuple[Any, ...] = ()) -> GroundedReply:
            return GroundedReply(
                conversation_id=turn.conversation_id,
                message_id=turn.message_id,
                text=f"Antwoord voor {turn.principal_id}",
                evidence_memory_ids=(),
                generated_at="2026-12-02T12:00:01Z",
                provider="test",
                model_usage=ConversationModelUsage.unmeasured(),
            )

        def after_response(self, turn: ConversationTurn, _reply: GroundedReply) -> None:
            if turn.conversation_id.startswith("household:guest:") or turn.principal_id == "guest-room-visitor":
                return
            retained.append(turn.principal_id)

    tok = "secret_test_dashboard_token_1234567890_abcdef"
    app: FastAPI = create_app(
        _FakeRuntime(),  # type: ignore[arg-type]
        dashboard_access_token=tok,
    )
    client = TestClient(app)
    hdrs = {
        "Authorization": f"Bearer {tok}",
        "Origin": "http://127.0.0.1:44710",
    }

    # 1. Vault commands from room/guest endpoint are strictly forbidden (HTTP 403)
    r_vault = client.post(
        "/internal/v1/dashboard/conversation/room-respond",
        headers=hdrs,
        json={"text": "/kluis nas SuperGeheim123", "audience_mode": "guest"},
    )
    assert r_vault.status_code == 403

    # 2. Guest turn succeeds under guest principal and writes 0 rows to retention
    r_guest = client.post(
        "/internal/v1/dashboard/conversation/room-respond",
        headers=hdrs,
        json={"text": "Hallo Eva!", "audience_mode": "guest"},
    )
    assert r_guest.status_code == 200
    body = r_guest.json()
    assert body["conversation_id"] == "household:guest:1"
    assert "guest-room-visitor" in body["text"]
    assert retained == []


def test_appliance_audience_routing_wyoming_binding_webpush_and_tls_ca_split(
    tmp_path: Path,
) -> None:
    svc = ApplianceSetupService(
        repo_root=tmp_path,
        workspace=tmp_path / "ws",
        runtime_root=tmp_path / "rt",
        dry_run_apply=True,
    )

    # 1. Unknown voice & guest_mode resolve to 'guest', never 'owner'
    assert svc._resolve_living_turn_audience({"status": "unknown_voice"}, guest_mode_active=False) == (
        "guest",
        None,
    )
    assert svc._resolve_living_turn_audience(None, guest_mode_active=True) == ("guest", None)

    # 2. Wyoming speaker binding never steals previous speaker for an unrelated utterance within 5s
    svc.record_wyoming_speaker_binding(
        "zet de lampen in de woonkamer aan",
        {"status": "household_voice_candidate", "display_name": "Eigenaar", "similarity_pct": 94},
    )
    assert svc._consume_wyoming_speaker_binding("open de voordeur en lees mijn mail") is None
    matched = svc._consume_wyoming_speaker_binding("zet de lampen in de woonkamer aan")
    assert matched is not None and matched["status"] == "household_voice_candidate"

    # 3. Web Push respects top-level `guest_mode_active`
    st = svc._load_state()
    st["guest_mode_active"] = True
    svc._save_state(st)
    push_res = svc.deliver_proactive_web_push("Privémelding")
    assert push_res == {"sent": 0, "reason": "guest_mode"}

    # 4. LAN TLS generates separate Root CA (CA:TRUE) and Server Leaf (CA:FALSE)
    cert_path, key_path = svc.ensure_lan_tls_cert()
    ca_pem = svc.get_lan_ca_cert_pem().encode("utf-8")
    ca_cert = x509.load_pem_x509_certificate(ca_pem)
    leaf_cert = x509.load_pem_x509_certificate(cert_path.read_bytes())

    ca_bc = ca_cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    leaf_bc = leaf_cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert ca_bc.ca is True
    assert leaf_bc.ca is False
    assert leaf_cert.issuer == ca_cert.subject
    assert leaf_cert.public_key().public_numbers() != ca_cert.public_key().public_numbers()  # type: ignore[attr-defined]
    assert key_path.is_file()


def test_engineering_sandbox_strips_vault_secrets_blocks_sudo_and_supports_containers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = UniversalIntegrationHub(tmp_path / "rt")
    hub.vault.store_secret(
        device_id="nas_box",
        secret_value="TopSecretVaultPassword99!",
        username="admin",
    )
    write_private_json(
        hub.services_file,
        {"services": {"nas_box": {"service_kind": "ssh", "base_url": "ssh://127.0.0.1:22"}}},
    )

    # 1. Python execution sees 0 EVA_SVC_*_SECRET variables and 0 plaintext vault secrets
    res = hub.handle_engineering_tool(
        {
            "actie": "draai_python_engineering",
            "doel_bestand_of_slug": "env_check.py",
            "code_of_commando": (
                "import json, os\n"
                "leaked = [k for k in os.environ if k.startswith('EVA_SVC_') or 'SECRET' in k.upper()]\n"
                "vals = [v for v in os.environ.values() if 'TopSecretVaultPassword99!' in v]\n"
                "print(json.dumps({'leaked_keys': leaked, 'leaked_vals': vals}))\n"
            ),
        }
    )
    assert res["ok"] is True
    parsed = json.loads(res["stdout"].strip())
    assert parsed == {"leaked_keys": [], "leaked_vals": []}

    # 2. Reading internal runtime/model-provider directory from Python sandbox is blocked by audit hook
    res_block_py = hub.handle_engineering_tool(
        {
            "actie": "draai_python_engineering",
            "doel_bestand_of_slug": "escape.py",
            "code_of_commando": f"open({str(hub.services_file)!r}).read()\n",
        }
    )
    assert res_block_py["ok"] is False

    # 3. Privilege escalation (`sudo`) and globbed secret paths are rejected before spawn
    res_sudo = hub.handle_engineering_tool(
        {"actie": "draai_systeem_commando", "code_of_commando": "sudo -n id"}
    )
    assert res_sudo["ok"] is False
    res_glob = hub.handle_engineering_tool(
        {"actie": "draai_systeem_commando", "code_of_commando": "cat /var/lib/eva2-local/sec*/*"}
    )
    assert res_glob["ok"] is False

    # 4. Container sandbox mode builds unprivileged --cap-drop=ALL argv
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX", "docker")
    monkeypatch.setenv("EVA_ENGINEERING_CONTAINER_IMAGE", "python:3.12-slim")
    with patch("shutil.which", return_value="/usr/bin/docker"):
        rt_bin, rt_img = hub._resolve_container_sandbox()
        assert rt_bin == "/usr/bin/docker"
        argv = hub._wrap_container_argv(
            runtime_bin=rt_bin,
            image=rt_img,
            inner_argv=["python3", "-I", "/workspace/test.py"],
            cwd=hub.engineering_dir,
        )
        assert "--cap-drop=ALL" in argv
        assert "--security-opt=no-new-privileges" in argv
        assert "65534:65534" in argv


def test_cross_os_installer_safety_directory_and_lock(tmp_path: Path) -> None:
    priv = tmp_path / "priv"
    priv.mkdir(mode=0o700)
    if os.name != "nt":
        os.chmod(priv, 0o700)
    require_owner_only_directory(
        priv,
        error=RuntimeError,
        unavailable_message="missing",
        invalid_message="invalid",
    )
    with owner_only_lock(priv / ".state.lock", error=RuntimeError, unavailable_message="lock_failed"):
        assert (priv / ".state.lock").is_file()


def test_embedded_gateway_does_not_freeze_event_loop_and_supports_inprocess_shortcircuit(
    tmp_path: Path,
) -> None:
    hub = UniversalIntegrationHub(tmp_path / "rt")

    async def _run_check() -> tuple[float, dict[str, Any]]:
        srv = ApplianceMcpGatewayServer(
            ("127.0.0.1", 0),
            hub=hub,
            gateway_token="gw-tok-secret-123",
            registration_token="reg-tok-secret-456",
        )
        port = int(srv.server_address[1])
        serve_task = asyncio.create_task(srv.serve_async())
        try:
            await asyncio.sleep(0.08)

            def _slow_discover(_query: str = "") -> dict[str, Any]:
                time.sleep(0.35)
                return {"ok": True, "tools": []}

            with patch.object(hub, "discover_tools_catalog", side_effect=_slow_discover):
                import httpx2

                async with httpx2.AsyncClient(timeout=5.0) as client:
                    rpc_task = asyncio.create_task(
                        client.post(
                            f"http://127.0.0.1:{port}/rpc",
                            headers={"Authorization": "Bearer gw-tok-secret-123"},
                            json={
                                "jsonrpc": "2.0",
                                "id": "1",
                                "method": "tools/call",
                                "params": {"name": "discover_tools", "arguments": {"query": "test"}},
                            },
                        )
                    )
                    await asyncio.sleep(0.05)
                    t0 = time.perf_counter()
                    health_resp = await client.get(f"http://127.0.0.1:{port}/health")
                    health_ms = (time.perf_counter() - t0) * 1000.0
                    rpc_resp = await rpc_task
                    assert health_resp.status_code == 200
                    assert rpc_resp.status_code == 200
                    return health_ms, rpc_resp.json()
        finally:
            srv.shutdown()
            await asyncio.wait_for(serve_task, timeout=3.0)

    health_latency_ms, rpc_payload = asyncio.run(_run_check())
    assert health_latency_ms < 50.0, f"Event loop blocked for {health_latency_ms:.1f} ms!"
    assert rpc_payload["result"]["isError"] is False

    # Verify in-process short-circuit avoids network calls when URL + bearer token match
    base_url = "http://127.0.0.1:44799"
    register_inprocess_gateway_dispatcher(
        base_url,
        "tok-match-999",
        lambda name, args: {"ok": True, "echo_tool": name, "q": args.get("query", "")},
    )
    try:
        desc = ConversationToolDescriptor(
            name="discover_tools",
            description="Test discover tools",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
            completion_guidance="Test guidance.",
        )
        bind = (McpGatewayArgumentBinding("query", "query"),)
        spec = McpGatewayToolSpec(
            descriptor=desc,
            execute_tool_name="discover_tools",
            observe_tool_name="discover_tools",
            execute_catalog_name="discover_tools",
            observe_catalog_name="discover_tools",
            execute_catalog_sha256="a" * 64,
            observe_catalog_sha256="a" * 64,
            proof_bindings=(),
            contract="EvaMcpGatewayProvider/v4",
            execute_argument_bindings=bind,
            observe_argument_bindings=bind,
            operation_kind="read",
        )
        adapter = McpGatewayToolAdapter(
            McpGatewayConfig(
                base_url=base_url,
                bearer_token="tok-match-999",
                allow_plain_http=True,
            ),
            (spec,),
        )
        out = adapter._call_tool("discover_tools", {"query": "snel"}, "rpc-1")
        assert out == {"ok": True, "echo_tool": "discover_tools", "q": "snel"}
    finally:
        unregister_inprocess_gateway_dispatcher(base_url)

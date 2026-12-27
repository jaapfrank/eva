"""Verification tests for Issue #78: aiogram v3 adapter & Core process consolidation."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
from typing import Any
from urllib import request as urllib_request

from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.app import create_app
from eva.adapters.connectors.telegram import (
    TelegramBotApiAdapter,
    TelegramBotReadOnlyProbe,
    probe_telegram_bot_username,
)
from eva.application.conversation import (
    ConversationTurn,
    GroundedReply,
    publish_conversation_text,
)
from eva.application.installer import InstallerProviderProbeError
from eva.application.memory_audience import MemoryAudience
from eva.application.telegram_ingress import TelegramInboundMessage
from eva.bootstrap.appliance_mcp_gateway_cli import build_embedded_gateway_server
from eva.bootstrap.telegram_ingress import InProcessLivingCoreTurnAdapter
from eva.operations.appliance_setup import ApplianceSetupService


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_zero_raw_https_telegram_connections_and_canary_deleted() -> None:
    src_eva = REPO_ROOT / "src" / "eva"
    offenders: list[str] = []
    for py_file in src_eva.rglob("*.py"):
        txt = py_file.read_text(encoding="utf-8")
        if 'HTTPSConnection("api.telegram.org"' in txt or "HTTPSConnection('api.telegram.org'" in txt:
            offenders.append(str(py_file.relative_to(REPO_ROOT)))
    assert offenders == []

    assert not (src_eva / "application" / "telegram_canary.py").exists()
    assert not (src_eva / "adapters" / "postgres" / "telegram_group_observation.py").exists()
    assert not (src_eva / "adapters" / "connectors" / "installer_telegram_probe.py").exists()


def test_aiogram_probe_and_adapter_against_local_bot_api() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class BotHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw.decode("utf-8")) if raw else {}
            calls.append((self.path, body))
            if self.path.endswith("/getMe"):
                resp = {
                    "ok": True,
                    "result": {
                        "id": 777000111,
                        "is_bot": True,
                        "first_name": "Eva",
                        "username": "EvaApplianceBot",
                    },
                }
            elif self.path.endswith("/sendMessage"):
                resp = {
                    "ok": True,
                    "result": {
                        "message_id": 88,
                        "chat": {"id": int(body["chat_id"]), "type": "private"},
                        "text": body["text"],
                        "reply_to_message": {"message_id": 10},
                    },
                }
            else:
                resp = {"ok": False, "error_code": 404, "description": "Not Found"}
            data = json.dumps(resp).encode("utf-8")
            self.send_response(200 if resp["ok"] else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), BotHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        valid_token = "777000111:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
        probe = TelegramBotReadOnlyProbe(
            api_base_url=base_url,
            allow_insecure_loopback_test=True,
        )
        obs = probe.read_only_probe(
            secret=memoryview(valid_token.encode("ascii")),
            timeout_seconds=3.0,
        )
        assert obs.outcome == "ready"
        assert obs.reason_code == "verified"
        assert probe_telegram_bot_username(valid_token, api_base_url=base_url) == "EvaApplianceBot"

        with pytest.raises(InstallerProviderProbeError) as bad_tok:
            probe.read_only_probe(secret=memoryview(b"not-a-token"), timeout_seconds=2.0)
        assert bad_tok.value.reason_code == "unauthorized"

        adapter = TelegramBotApiAdapter(
            bot_token=valid_token,
            api_base_url=base_url,
            timeout_seconds=3,
        )
        env = adapter.call_envelope("sendMessage", {"chat_id": "42", "text": "Hallo"})
        assert env is not None and env["ok"] is True
        inbound = TelegramInboundMessage(
            1, "42", 10, 42, datetime(2026, 12, 2, 4, 0, tzinfo=UTC), "Vraag"
        )
        assert adapter.send_reply(inbound, "Antwoord") == "telegram:42:88"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_embedded_gateway_lifespan_and_inprocess_turn_adapter(tmp_path: Path) -> None:
    rt_root = tmp_path / "runtime"
    (rt_root / "secrets").mkdir(parents=True)
    gw_server = build_embedded_gateway_server(rt_root, host="127.0.0.1", port=0)
    assert gw_server is not None
    bound_port = gw_server.server_address[1]
    assert bound_port > 0

    class _CoreRuntime:
        def __init__(self) -> None:
            self.after_called: list[str] = []
            self.stopped: list[tuple[str, str | None]] = []

        @asynccontextmanager
        async def embedded_lifespan(self):  # type: ignore[no-untyped-def]
            task = asyncio.create_task(gw_server.serve_async())
            for _ in range(40):
                if getattr(gw_server._uvicorn, "started", False):
                    break
                await asyncio.sleep(0.05)
            try:
                yield
            finally:
                gw_server.shutdown()
                await asyncio.wait_for(task, timeout=3.0)
                gw_server.server_close()

        def admit_turn_audience(self, turn: ConversationTurn) -> None:
            return None

        def respond(self, turn: ConversationTurn, recent_messages=()):  # type: ignore[no-untyped-def]
            _ = recent_messages
            publish_conversation_text("In-process ", tools_disabled=True, final_answer=False)
            publish_conversation_text("antwoord!", tools_disabled=True, final_answer=True)
            return GroundedReply(
                turn.conversation_id,
                turn.message_id,
                "In-process antwoord!",
                (),
                turn.occurred_at,
                "test-model",
            )

        def after_response(self, turn: ConversationTurn, reply: GroundedReply) -> None:
            _ = reply
            self.after_called.append(turn.message_id)

        def request_turn_stop(self, turn: ConversationTurn, *, request_message_id: str | None = None) -> str:
            self.stopped.append((turn.message_id, request_message_id))
            return turn.message_id

    core_rt = _CoreRuntime()
    app = create_app(core_rt)  # type: ignore[arg-type]
    with TestClient(app) as client:
        # Canary endpoint is permanently retired (404)
        assert client.post("/internal/v1/telegram/canary/respond", json={}).status_code == 404

        # Embedded FastMCP gateway is live inside the same lifespan!
        with urllib_request.urlopen(f"http://127.0.0.1:{bound_port}/health", timeout=3.0) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        assert health == {"status": "healthy", "transport": "mcp_streamable_http"}

    # In-process Telegram -> Core turn adapter streams deltas & handles stop without HTTP hop
    inproc = InProcessLivingCoreTurnAdapter(
        core_rt, tenant_id="family", installation_id="home"
    )
    msg = TelegramInboundMessage(
        5, "42", 11, 42, datetime(2026, 12, 2, 4, 0, tzinfo=UTC), "Test"
    )
    deltas: list[str] = []
    reply = inproc.respond_stream(
        msg,
        principal_id="person:owner",
        audience=MemoryAudience.private_person(principal_id="person:owner"),
        on_delta=deltas.append,
    )
    assert reply.text == "In-process antwoord!"
    assert "".join(deltas) == "In-process antwoord!"

    stop_msg = TelegramInboundMessage(
        6, "42", 12, 42, datetime(2026, 12, 2, 4, 0, 1, tzinfo=UTC), "/stop"
    )
    inproc.stop_pending(
        msg,
        stop_message=stop_msg,
        principal_id="person:owner",
        audience=MemoryAudience.private_person(principal_id="person:owner"),
    )
    assert core_rt.stopped == [("telegram:42:11", "telegram:42:12")]

    # ApplianceSetupService reuses a single UniversalIntegrationHub instance
    svc = ApplianceSetupService(
        workspace=tmp_path / "ws",
        runtime_root=rt_root,
        repo_root=tmp_path / "repo",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
    )
    assert svc._integration_hub() is svc._integration_hub()


def test_private_delivery_observation_requires_matching_household_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from eva.application.household_observation import HouseholdObservationLedger
    from eva.application.household_head_settings import HouseholdHeadSettings

    ledger = HouseholdObservationLedger(state_file=tmp_path / "obs" / "state.json", release_id="sample")
    runtime = SimpleNamespace(_household_observation=ledger, _dashboard_owner_principal_id="person:test")
    adapter = InProcessLivingCoreTurnAdapter(runtime, tenant_id="test", installation_id="sample")
    context = dict(allowed=True, person_principal_id="person:test", speaker_role="gezinshoofd")
    monkeypatch.setattr(HouseholdHeadSettings, "build_turn_context", lambda *_a, **_kw: context)
    adapter.observe_private_delivery("person:other", "101")
    adapter.observe_private_delivery("person:test", "-101")
    adapter.observe_private_delivery("person:test", "101")
    context.update(speaker_role="gast")
    adapter.observe_private_delivery("person:test", "101")
    metrics = ledger.snapshot(include_external_probe=False)["symbiotic_metrics"]
    assert metrics["channel_turns"]["telegram"] == 1
    context.update(speaker_role="gezin", person_principal_id="person:other", speaker_name="owner")
    adapter.observe_private_delivery("person:other", "102")
    metrics = ledger.snapshot(include_external_probe=False)["symbiotic_metrics"]
    assert metrics["channel_turns"]["telegram"] == 2
    assert metrics["turns_shared_household"] == 1
    assert "person:test" not in (tmp_path / "obs" / "state.json").read_text()

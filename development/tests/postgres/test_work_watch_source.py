"""Private source pins from an actual local gateway and a disposable PostgreSQL journal."""

import asyncio
import json
from contextlib import AbstractContextManager
from dataclasses import replace
from typing import cast

import pytest
from tests.connectors.test_mcp_gateway import _catalog_row, _gateway, _read_spec, _spec
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414

from eva.adapters.connectors.mcp_gateway import McpGatewayConfig, McpGatewayToolAdapter
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.external_conversation_tools import (
    PostgresExternalConversationTools,
)
from eva.adapters.postgres.work_watch_source import WorkWatchSource, _digest
from eva.application.conversation import (
    ConversationActionCall,
    ConversationConflict,
    ConversationTurn,
    GroundedReply,
)
from eva.application.orchestration import AsyncToolPort
from eva.contracts.canonical_json import canonical_sha256
from eva.providers.mcp_autonomy import _SourceTurnLoader
from eva.providers.mcp_owner_authority import McpOwnerAuthority


def _evidence(value):
    return {"source": "mcp_gateway_read", "observation": value, "observation_sha256": canonical_sha256(value)}


def test_complete_value_and_escaped_pointer_are_hashed_without_interpreting_strings():
    data = {"rev/~": [{"": "unchanged"}], "stamp": 7}
    proof = _evidence(data)
    assert _digest(proof, "") == canonical_sha256(data)
    assert _digest(proof, "/rev~1~0/0/") == canonical_sha256("unchanged")
    for pointer in ("#", "a", "/missing", "/rev~1~0/00", "/rev~1~0/١", "/rev~1~0/-", "/~2"):
        with pytest.raises(ValueError):
            _digest(proof, pointer)


@pytest.mark.parametrize("extra", [
    {"ok": False}, {"error": "failed"}, {"has_more": True}, {"truncated": True},
    {"contract": "EvaStoredConnectorResult/v1"}, {"status": "unavailable"}, {"nextCursor": "next"},
])
def test_bad_result_is_not_a_change_even_if_selected_field_exists(extra):
    with pytest.raises(ValueError):
        _digest(_evidence({"rev": 42, **extra}), "/rev")


def test_explicit_source_binding_survives_projection_and_auto_selection_is_refused():
    data = {"ok": True, "service_id": "alpha", "source_kind": "email", "unread_count": 1,
            "recent_messages": [{"uid": "22", "uidvalidity": "9", "unread": True}]}
    args = {"kind": "email", "service_id": "alpha", "limit": 1}
    pointer = "/recent_messages/0/uid"
    assert _digest(_evidence(data), pointer, args) == canonical_sha256("22")
    assert _digest(_evidence(dict(data, unread_count=0)), pointer, args) == canonical_sha256("22")
    for changed in (dict(args, service_id=""), dict(args, service_id="other"), dict(args, kind="calendar")):
        with pytest.raises(ValueError):
            _digest(_evidence(data), pointer, changed)
    with pytest.raises(ValueError):
        _digest(_evidence({"ok": True, "recent_messages": []}), "/recent_messages", args)


def _fixture(engine, tmp_path, name, url, spec):
    path = tmp_path / "authority.json"
    path.write_text(json.dumps({
        "contract": "OwnerConnectorMandate/v1", "mandate_id": name, "tenant_id": name,
        "installation_id": "home", "owner_principal_id": "owner", "issued_at": "2020-01-01T00:00:00Z",
        "authorization_source": "synthetic fixture", "enabled": True, "public_https": True, "local_networks": [],
    }))
    path.chmod(0o600)
    authority = McpOwnerAuthority(engine, str(path))
    turn = ConversationTurn.private(name, "home", "owner", "dashboard:demo", "watch-message",
                                    "Check the selected value", "2026-09-10T09:00:00Z")
    PostgresConversationJournal(engine, authority.scope).admit(turn)

    def factory():
        return McpGatewayToolAdapter(McpGatewayConfig(url, "fixture", allow_plain_http=True), (spec,))

    source = WorkWatchSource(engine, authority=authority, gateway_factory=factory,
                             load_source_turn=_SourceTurnLoader(engine, authority))
    gateway = factory()
    asyncio.run(gateway.verify_catalog())
    route = PostgresExternalConversationTools(engine, gateway.planner(), cast(AsyncToolPort, gateway),
                                               authorize_turn=authority.authorize_turn)
    return source, turn, route


def _call(route, turn, step=0):
    call = ConversationActionCall(f"read-{step}", "echo_proof", {"message": "fixture-payload"})
    assert route.execute(turn, call, step_index=step).output["status"] == "verified"


def test_reobserve_exact_read_and_refuse_changed_catalog_or_revoked_mandate(database, tmp_path, monkeypatch):
    with cast(AbstractContextManager, _gateway()) as (url, handler):
        source, turn, route = _fixture(database, tmp_path, "watch-read", url, _read_spec())
        _call(route, turn)
        pin = source.pin(turn, "echo_proof", "/text")
        assert "fixture-payload" not in json.dumps(pin)
        assert pin["sha256"] == canonical_sha256("fixture-payload")
        assert len(handler.calls) == 1
        journal = PostgresConversationJournal(database, source.authority.scope)
        journal.commit_reply(turn, GroundedReply(turn.conversation_id, turn.message_id, "Gepland.", (),
                                                 "2026-09-10T09:00:01Z", "fixture"))
        assert source.observe(turn, pin) == pin["sha256"]

        def update(self):
            if self.path != "/rpc":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.calls.append(body)
            self._json({"jsonrpc": "2.0", "id": body["id"], "result": {
                "isError": False, "structuredContent": {"text": "revised"}, "content": []}})

        monkeypatch.setattr(handler, "do_POST", update)
        assert source.observe(turn, pin) == canonical_sha256("revised")
        assert len(handler.calls) == 3
        assert all(call["params"] == handler.calls[0]["params"] for call in handler.calls)
        for changes in ({"sha256": "0"*64}, {"pointer": ""}, {"action_name": "other"}, {"extra": True}):
            with pytest.raises(ValueError):
                source.observe(turn, dict(pin, **changes))
        with pytest.raises(ValueError):
            source.pin(replace(turn, text="Different ingress"), "echo_proof", "")
        with pytest.raises((ValueError, ConversationConflict)):
            source.pin(replace(turn, conversation_id="dashboard:other"), "echo_proof", "")
        with monkeypatch.context() as blocked:
            blocked.setattr(source, "authorize_turn", lambda _: False)
            with pytest.raises(ValueError):
                source.observe(turn, pin)
        with monkeypatch.context() as changed:
            changed.setattr(handler, "catalog", [_catalog_row(name="other")])
            with pytest.raises(RuntimeError):
                source.observe(turn, pin)
        source.authority.stop(turn)
        with pytest.raises(ConversationConflict):
            source.observe(turn, pin)
        assert len(handler.calls) == 3


@pytest.mark.parametrize("effect", [False, True])
def test_no_effect_or_ambiguous_read_can_be_watched(database, tmp_path, effect):
    with cast(AbstractContextManager, _gateway()) as (url, handler):
        name = "watch-effect" if effect else "watch-ambiguous"
        source, turn, route = _fixture(database, tmp_path, name, url, _spec() if effect else _read_spec())
        with pytest.raises(ValueError):
            source.pin(turn, "echo_proof", "")
        _call(route, turn)
        if not effect:
            _call(route, turn, 1)
        before = len(handler.calls)
        with pytest.raises(ValueError):
            source.pin(turn, "echo_proof", "")
        assert len(handler.calls) == before


@pytest.mark.parametrize("flag", ["ok", "complete", "success"])
def test_watch_requires_a_real_boolean_and_the_full_observation_hash(flag):
    data = {"rev": 42, "additional": ["original"], flag: True}
    assert _digest(_evidence(data), "/rev") == canonical_sha256(42)
    with pytest.raises(ValueError, match="Incomplete"):
        _digest(_evidence({**data, flag: 1}), "/rev")
    proof = _evidence(data)
    proof["observation"]["additional"] = ["changed after verification"]
    with pytest.raises(ValueError, match="invalid gateway read evidence"):
        _digest(proof, "/rev")


def test_read_authority_revoked_during_observation_discards_the_result(database, tmp_path):
    with cast(AbstractContextManager, _gateway()) as (url, handler):
        source, turn, route = _fixture(database, tmp_path, "watch-revoked", url, _read_spec())
        _call(route, turn)
        pin = source.pin(turn, "echo_proof", "/text")
        source.authorize_turn = lambda _: len(handler.calls) == 1
        with pytest.raises(ValueError, match="No current read authority"):
            source.observe(turn, pin)
        assert len(handler.calls) == 2

"""An original private order survives a real card, vault and scheduler restart. No live accounts."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from tests.postgres.test_login_receipt import _ARGS, _card_gateway, _card_spec, _open
from tests.postgres.test_recurring_private_work import _runs, _start, _succeed, _view
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_scheduled_tool_nullability import configured, strict_arguments

from eva.adapters.connectors.mcp_gateway import McpGatewayConfig, McpGatewayToolAdapter
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions as Actions
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.application.conversation import ConversationActionCall as Call, GroundedReply
from eva.application.orchestration import AsyncToolPort
from eva.bootstrap.telegram_ingress import _verified_card_id
from eva.bootstrap.work_watch import configured_watch_source
from eva.operations.appliance_setup import ApplianceSetupError, ApplianceSetupService
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.common import write_private_json
from eva.providers.mcp_owner_authority import McpOwnerAuthority
from eva.providers.procedure_reference_actions import ProcedureReferenceActions

SID = _ARGS["service_id"]
SECRET = "synthetic-only"
STEP = timedelta(minutes=5)


def save_form(hub, request, **changes):
    service = SimpleNamespace(
        runtime_root=hub.runtime_root, _load_state=lambda: {}, _integration_hub=lambda: hub,
        dry_run_apply=False, _sync_household_head_settings=lambda: None, living_stage_snapshot=lambda: {},
        _auto_resume_goal_nl=Mock(side_effect=AssertionError("synthetic goal must never run")))
    return ApplianceSetupService.connect_universal_service(cast(ApplianceSetupService, service), {
        **_ARGS, "base_url": _ARGS["default_url"], "request_id": request["request_id"],
        "secret": SECRET, "auto_resume_turn": True, **changes})


@contextmanager
def _case(database, tmp_path, monkeypatch, label):
    svc, original, clock = configured(database, "login-" + label)
    turn = replace(original, message_id="login-request", text="Controleer iedere vijf minuten de stand.")
    journal = PostgresConversationJournal(database, svc.conversation_scope)
    journal.admit(turn)
    path = tmp_path / "private/mcp-owner-mandate.json"
    write_private_json(path, {"contract": "OwnerConnectorMandate/v1", "mandate_id": "test",
        "tenant_id": turn.tenant_id, "installation_id": turn.installation_id,
        "owner_principal_id": turn.principal_id, "enabled": True, "public_https": True,
        "issued_at": "2020-01-01T00:00:00Z", "authorization_source": "test", "local_networks": []})
    values = {"count": 12}
    wire = Mock(side_effect=lambda *a, **k: (
        (200, {}, json.dumps(values).encode()) if k["headers"].get("X-API-Key") == SECRET else (401, {}, b"{}")))
    monkeypatch.setattr(UniversalIntegrationHub, "_http_request", wire)
    with _card_gateway(tmp_path, monkeypatch) as (url, handler, hub):
        def factory():
            return McpGatewayToolAdapter(McpGatewayConfig(url, "fixture", allow_plain_http=True), (_card_spec(),))

        def restart():
            authority = McpOwnerAuthority(database, str(path))
            route = ProcedureReferenceActions(database, authority=authority, gateway_factory=factory,
                                              authorize_turn=authority.authorize_turn)
            svc.watch_source = configured_watch_source(database, SimpleNamespace(external_tools=(route,)))
            return ScheduledOwnerWork(svc)

        scheduler = restart()
        gateway = factory()
        route = PostgresExternalConversationTools(database, gateway.planner(allow_unverified=True),
                                                  cast(AsyncToolPort, gateway))

        def plan(step=2, **changes):
            spec = {"task": "Controleer de stand.", "run_at": None, "after_login": SID,
                    "after_schedule_id": None, "after_work_id": None, **changes}
            call = Call(f"plan-{step}", "schedule_digital_work", cast(dict, strict_arguments(spec)))
            return Actions(database, svc).execute(turn, call, step_index=step).output

        def commit():
            journal.commit_reply(turn, GroundedReply(turn.conversation_id, turn.message_id, "Koppelvak geopend.",
                                                        (), turn.occurred_at, "test"))
        yield SimpleNamespace(**locals())


def test_login_preserves_original_work_and_dispatches_once_after_verification(database, tmp_path, monkeypatch):
    with _case(database, tmp_path, monkeypatch, "once") as c:
        assert c.plan(0)["status"] == "invalid_input"
        card = _open(c.route, c.turn)["request"]
        runtime = SimpleNamespace(_delegated_work_owner_service=c.svc)
        assert _verified_card_id(runtime, c.turn) == card["request_id"]
        assert _verified_card_id(runtime, c.original) is None
        from eva.bootstrap.telegram_ingress import _pending_vault_callbacks
        from eva.operations.vault_fill_link import verify_pending_vault_fill_token

        monkeypatch.setattr("eva.data_paths.runtime_data_dir", lambda: tmp_path)
        monkeypatch.setattr("eva.bootstrap.telegram_ingress._detect_lan_appliance_origin", lambda: "https://local.test")
        monkeypatch.setenv("EVA_DELEGATED_WORK_OWNER_PRINCIPAL_ID", c.turn.principal_id)
        _, mint = _pending_vault_callbacks()
        assert mint(c.turn.principal_id, "") is None
        assert mint(c.turn.principal_id, "bound:" + "0" * 32) is None
        link = mint(c.turn.principal_id, "bound:" + card["request_id"])
        assert link and link.startswith("https://local.test/kluis-invullen/")
        assert verify_pending_vault_fill_token(tmp_path, link.split("/")[-1]) == card
        assert c.plan(2, after_login="other")["status"] == "invalid_input"
        assert not c.scheduler.list()["schedules"]
        result = c.plan(3)
        assert result["status"] == "verified"
        assert c.plan(3) == result
        assert c.plan(4)["status"] == "verified"
        assert _view(c.svc)["dependency"] == {"state": "waiting", "after_login": SID}
        assert card["request_id"] not in json.dumps(_view(c.svc))
        c.commit()
        scheduler = c.restart()
        assert scheduler.run_once() == "idle" and not c.wire.called
        with pytest.raises(ApplianceSetupError):
            save_form(c.hub, card, secret="wrong")
        assert scheduler.run_once() == "idle" and not _runs(c.svc)
        assert save_form(c.hub, card)["ok"]
        assert _verified_card_id(runtime, c.turn) is None
        assert c.restart().run_once() == "dispatched"
        active = _start(c.svc, c.clock, _view(c.svc)["work_id"])
        assert SID in active.spec.task and SECRET not in active.spec.task and "Controleer de stand" in active.spec.task
        assert active.spec.source.message_id == c.turn.message_id
        _succeed(c.svc, active, c.clock, "Gelezen.")
        assert c.restart().run_once() == "idle"
        assert len(_runs(c.svc)) == 1 and len(c.handler.calls) == 1


@pytest.mark.parametrize("reason", ["replacement", "cancel", "expiry"])
def test_other_login_or_stop_never_releases_the_old_task(database, tmp_path, monkeypatch, reason):
    with _case(database, tmp_path, monkeypatch, reason) as c:
        card = _open(c.route, c.turn)["request"]
        assert c.plan()["status"] == "verified"
        if reason == "replacement":
            other = c.hub.record_connection_request(_ARGS)["request"]
            with pytest.raises(ApplianceSetupError):
                save_form(c.hub, card)
            assert save_form(c.hub, other)["ok"]
        elif reason == "cancel":
            c.scheduler.cancel(_view(c.svc)["schedule_id"])
            assert save_form(c.hub, card)["ok"]
        else:
            c.hub.pending_file.unlink()
        assert c.restart().run_once() == ("idle" if reason == "cancel" else "blocked")
        assert not _runs(c.svc)


def test_authenticated_watch_survives_login_and_restart(database, tmp_path, monkeypatch):
    with _case(database, tmp_path, monkeypatch, "watch") as c:
        card = _open(c.route, c.turn)["request"]
        args = {"repeat_minutes": 5, "repeat_basis": "iedere vijf minuten"}
        assert c.plan(2, watch={"action_name": "use_vault_service", "pointer": "/unread_count"}, **args)["status"] == "invalid_input"
        assert c.plan(3, watch={"action_name": "use_vault_service", "pointer": "/data/count"}, **args)["status"] == "verified"
        c.commit()
        assert c.restart().run_once() == "idle" and not c.wire.called
        assert save_form(c.hub, card)["ok"]
        assert c.restart().run_once() == "unchanged" and not _runs(c.svc)
        c.clock[0] += STEP
        assert c.scheduler.run_once() == "unchanged"
        c.values["count"] += 1
        c.clock[0] += STEP
        assert c.restart().run_once() == "dispatched"
        active = _start(c.svc, c.clock, _view(c.svc)["work_id"])
        assert SID in active.spec.task
        _succeed(c.svc, active, c.clock, "Wijziging verwerkt.")
        c.clock[0] += STEP
        assert c.restart().run_once() == "unchanged" and len(_runs(c.svc)) == 1
        assert len(c.handler.calls) == 1

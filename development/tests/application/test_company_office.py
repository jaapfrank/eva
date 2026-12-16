"""Business operations from the private owner turn through the actual conversation provider."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from tests.application.test_contact_model import IDENTITY
from tests.application.test_conversation import _Memory
from tests.support.scripted_pydantic_conversation import (
    ScriptedCall,
    ScriptedPhase,
    ScriptedPydanticConversation,
)

from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.application.conversation import (
    ConversationActionCall,
    ConversationConflict,
    ConversationTurn,
    LivingConversation,
)
from eva.application.voice_context import VoiceContext, voice_context
from eva.bootstrap import company_tools as tools
from eva.bootstrap.company_pulse import CompanyPulse
from eva.contracts.canonical_json import canonical_json_bytes
from eva.operations.company_office import CompanyOffice

NOW = datetime(2026, 12, 16, 11, 0, tzinfo=UTC)
STAMP = NOW.isoformat().replace("+00:00", "Z")


@pytest.fixture
def owner(tmp_path, monkeypatch):
    principal, binding = uuid4(), uuid4()
    member = (tmp_path, str(principal), "Owner", "telegram:101", str(binding))
    service = SimpleNamespace(
        owner_principal_id=principal,
        principal_binding_id=binding,
        now=lambda: NOW,
        available_for=lambda turn: (
            turn.principal_id in (str(principal), "telegram:101")
        ),
        validate_authority=Mock(),
        execute=Mock(),
    )
    runtime = SimpleNamespace(
        _delegated_work_owner_service=service,
        _runtime_tenant_id="tenant",
        _runtime_installation_id="installation",
        _dashboard_owner_principal_id=principal,
        _dashboard_principal_binding_id=binding,
    )
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(tools, "_member", lambda *args: member)
    monkeypatch.setattr(tools, "guest_present", lambda: False)
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: False)
    provider = tools.CompanyActions(lambda: runtime)
    office = tools.office_for(service)
    assert office is not None
    authorize = Mock()
    for key in ("atlas", "koraal"):
        office.register(
            {
                "company_id": key,
                "name": key.title(),
                "goal": "Eerste bestelling " + key,
                "stage": "live",
                "experiments": ["organic"],
            },
            authorize,
        )

    def message(text, telegram=False):
        return ConversationTurn.private(
            "tenant",
            "installation",
            "telegram:101" if telegram else str(principal),
            "telegram:101" if telegram else "dashboard:" + str(binding),
            str(uuid4()),
            text,
            STAMP,
        )

    def ask(text, telegram=False):
        return provider.execute(
            message(text, telegram), ConversationActionCall("read", tools.NAME, {})
        ).output

    return SimpleNamespace(
        office=office,
        message=message,
        ask=ask,
        provider=provider,
        service=service,
        runtime=runtime,
        authorize=authorize,
        path=tmp_path,
    )


def source(key="atlas", now=NOW, paid=0, refund=0):
    return {
        "company_id": key,
        "as_of": now.isoformat(),
        "requests": [
            {
                "id": "q1",
                "channel": "organic",
                "test": False,
                "status": "open",
                "due_at": (NOW - timedelta(hours=1)).isoformat(),
            }
        ],
        "orders": [
            {
                "id": "order01",
                "channel": "organic",
                "request_id": "q1",
                "test": False,
                "paid_cents": paid,
                "refunded_cents": refund,
                "direct_cost_cents": 1800 if paid else 0,
            }
        ],
        "channel_costs": {"organic": 0},
    }


def test_background_followup_and_restart(owner):
    office = owner.office
    policy = Mock()
    tick = CompanyPulse()
    path = office.snapshot("atlas")
    path.write_bytes(canonical_json_bytes(source()))
    first = tick.consider(owner.runtime, NOW, policy)
    assert first and office.read("atlas")["brief"]["actions"][0]["kind"] == "request"
    assert tick.consider(owner.runtime, NOW, policy) is None
    assert tick.consider(owner.runtime, NOW + timedelta(minutes=3), policy) != first
    assert office.read("koraal")["brief"]["metrics"]["status"] == "missing"
    assert (
        CompanyPulse().consider(owner.runtime, NOW + timedelta(minutes=4), policy)
        == first
    )
    assert len(office.read("atlas")["history"]) == 1
    later = NOW + timedelta(minutes=6)
    path.write_bytes(canonical_json_bytes(source(now=later, paid=4200)))
    assert tick.consider(owner.runtime, later, policy) != first
    later += timedelta(minutes=6)
    path.write_bytes(canonical_json_bytes(source(now=later, paid=4200, refund=4200)))
    assert CompanyPulse().consider(owner.runtime, later, policy)
    row = office.read("atlas")
    assert [r["paid_orders"] for r in row["history"]] == [0, 1, 0]
    assert [r["contribution_cents"] for r in row["history"]] == [0, 2400, -1800]
    assert row["brief"]["metrics"]["open_requests"] == 0
    assert row["brief"]["actions"][0]["kind"] == "loss"
    assert len(office.read("koraal")["history"]) == 1
    owner.service.execute.assert_not_called()


def test_untrusted_or_rewound_feed_never_replaces_observation(owner):
    office = owner.office
    path = office.snapshot("atlas")
    path.write_bytes(canonical_json_bytes(source()))
    original = owner.ask("Wat heeft Atlas nodig?")["company"]
    assert original["metrics"]["overdue_requests"] == 1
    for invalid in [
        source("koraal"),
        source(now=NOW - timedelta(hours=1)),
        source(paid=200),
        dict(source(), script="do something"),
        None,
    ]:
        path.write_bytes(canonical_json_bytes(invalid))
        assert owner.ask("Bedrijfsupdate Atlas")["status"] == "unavailable"
    path.unlink()
    assert owner.ask("Bedrijfsupdate Atlas")["status"] == "unavailable"
    path.symlink_to(office._record("koraal"))
    assert owner.ask("Bedrijfsupdate Atlas")["status"] == "unavailable"
    assert tools.compact(office.read("atlas")["brief"]) == original
    assert len(office.read("atlas")["history"]) == 1


def test_company_controls_across_channels(owner):
    ask = owner.ask
    assert (
        "Baken"
        in ask("Voeg bedrijf Baken toe met als doel Rendabel testen", True)["text"]
    )
    assert (
        ask("Zet het doel voor Baken op Eerste klant")["profile"]["goal"]
        == "Eerste klant"
    )
    assert (
        ask("Bijdragedoel Baken 350 euro voor 2027-01-15")["profile"]["target_cents"]
        == 35000
    )
    assert ask("Knelpunt Baken toevoegen Meetcode")["profile"]["blockers"] == [
        "Meetcode"
    ]
    assert ask("Experiment Baken toevoegen winkels")["profile"]["experiments"] == [
        "winkels"
    ]
    assert (
        ask("Bedrijfsupdate Baken", True)["company"]["actions"][0]["kind"] == "blocker"
    )
    assert ask("Knelpunt Baken verwijderen Meetcode")["profile"]["blockers"] == []
    assert ask("Zet de bedrijfsfase van Baken op live")["profile"]["stage"] == "live"
    assert "gepauzeerd" in ask("Pauzeer bedrijfsbeheer voor Baken")["text"]
    assert owner.office.review("baken", NOW, owner.authorize) is None
    assert "hervat" in ask("Hervat bedrijfsbeheer voor Baken", True)["text"]
    assert ask("Hoe doen Atlas en Baken het?")["selection_required"] is True
    assert "Baken" not in str(ask("Wat is de prioriteit voor Atlas?", True))
    assert "Baken" in ask("Mijn bedrijven")["text"]
    assert (
        CompanyOffice(
            owner.path, "other", owner.service.principal_binding_id
        ).companies()
        == {}
    )
    assert (
        CompanyOffice(owner.path, owner.service.owner_principal_id, "other").companies()
        == {}
    )
    owner.service.execute.assert_not_called()


def test_concurrent_reviews_deduplicate(owner):
    with ThreadPoolExecutor(max_workers=5) as pool:
        rows = list(pool.map(lambda _: owner.ask("Bedrijfsupdate Atlas"), range(10)))
    assert len({r["company"]["evidence_id"] for r in rows}) == 1
    assert len(owner.office.read("atlas")["history"]) == 1


def test_private_boundary_and_no_project_handoff(owner, monkeypatch):
    provider = owner.provider
    message = owner.message("Start een bedrijfsanalyse voor Atlas")
    for turn in (
        replace(message, conversation_id="dashboard:other"),
        replace(message, conversation_id="telegram:-456"),
        replace(message, conversation_id="voice:private"),
        replace(message, project_id="other"),
    ):
        assert not provider.available_for(turn)
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert not provider.available_for(message)
    assert provider.explicit_action(message)
    assert not provider.explicit_action(
        owner.message("Kun je een bedrijfsanalyse voor Atlas starten?")
    )
    assert not provider.explicit_action(
        owner.message("Start geen bedrijfsanalyse voor Atlas")
    )
    guarded = provider.reply_guard(message, [])
    monkeypatch.setattr(tools, "guest_present", lambda: True)
    with pytest.raises(ConversationConflict):
        guarded("test")
    with pytest.raises(ConversationConflict):
        owner.ask("Bedrijfsupdate Atlas")
    owner.service.execute.assert_not_called()


def test_private_telegram_turn_selects_tool_with_scripted_model(owner):
    script = ScriptedPydanticConversation(
        (
            ScriptedPhase.deferred(ScriptedCall("inspect", tools.NAME, {})),
            ScriptedPhase.text("De aanvraag staat nog open."),
        )
    )
    owner.office.snapshot("atlas").write_bytes(canonical_json_bytes(source()))
    actions = PostgresConversationActions(Mock(), external_tools=(owner.provider,))
    model = PydanticConversationModel(
        auth_file=owner.path / "absent",
        model_backend=script.model,
        conversation_tools=(tools.COMPANY_TOOL,),
    )
    chat = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model)
    from eva.adapters.postgres.conversation_actions import isolated_conversation_tools

    with isolated_conversation_tools(tools.NAME):
        response = chat.respond(
            owner.message("Welke bedrijfsaanvragen van Atlas zijn te laat?", True)
        )
    assert not script.remaining_phases and "open" in response.text
    assert "q1" in repr(script.captures[-1]) and "Koraal" not in repr(
        script.captures[-1]
    )
    owner.service.execute.assert_not_called()


def test_private_initiative_only_after_live_change(owner, monkeypatch):
    from eva.bootstrap import family_life
    from eva.bootstrap.company_pulse import business_options

    member = tools._member(None, None, NOW)
    assert member is not None
    runtime = owner.runtime
    runtime._private_followup_store = SimpleNamespace(
        delivered_contact=lambda *args, **kwargs: None
    )
    monkeypatch.setattr(family_life, "_member", lambda *args: member)
    monkeypatch.setattr(family_life, "_preferences", lambda *args: {})
    monkeypatch.setattr(
        family_life, "_facts", lambda *a, **kw: ({"board": {"secret": "unrelated"}}, [])
    )
    monkeypatch.setattr(
        family_life,
        "private_initiative_day_context",
        lambda *a, **kw: {
            "available": True,
            "sources": [],
            "is_execution_permission": False,
        },
    )
    owner.ask("Bedrijfsupdate Atlas")
    assert not business_options(runtime, member, NOW)
    path = owner.office.snapshot("atlas")
    path.write_bytes(canonical_json_bytes(source()))
    pulse = CompanyPulse()
    assert pulse.consider(runtime, NOW, Mock())
    rows = family_life._read(runtime, member[1], NOW)
    assert len(rows) == 1
    key, ctx = rows[0]
    assert "secret" not in repr(ctx) and "Koraal" not in repr(ctx)
    assert ctx["family_moment"]["prepare"] and "q1" in repr(ctx)
    assert (
        key["episode"]
        == family_life._read(runtime, member[1], NOW + timedelta(minutes=3))[0][0][
            "episode"
        ]
    )
    assert not business_options(runtime, (*member[:4], "another-binding"), NOW)
    path.write_bytes(canonical_json_bytes(source(paid=200)))
    assert not family_life._read(runtime, member[1], NOW)
    owner.service.execute.assert_not_called()


def test_stale_data_masked_and_same_prefix(owner):
    owner.ask("Voeg bedrijf Atlas op Maat toe met als doel Herhaalorders")
    owner.ask("Zet het doel van Atlas op Maat op Eerste proef")
    assert owner.office.read("atlas-op-maat")["profile"]["goal"] == "Eerste proef"
    assert owner.office.read("atlas")["profile"]["goal"] == "Eerste bestelling atlas"
    owner.office.snapshot("atlas").write_bytes(
        canonical_json_bytes(source(now=NOW - timedelta(days=3), paid=12345))
    )
    result = owner.ask("Bedrijfsupdate Atlas")["company"]
    assert (
        result["stale"]
        and "paid_orders" not in result["metrics"]
        and "12345" not in str(result)
    )


def test_explicit_summary_without_model(owner):
    from eva.adapters.postgres.conversation_actions import isolated_conversation_tools

    actions = PostgresConversationActions(Mock(), external_tools=(owner.provider,))
    script = ScriptedPydanticConversation((ScriptedPhase.text("Unexpected call"),))
    model = PydanticConversationModel(
        auth_file=owner.path / "absent",
        model_backend=script.model,
        conversation_tools=(tools.COMPANY_TOOL,),
    )
    chat = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model)
    with isolated_conversation_tools(tools.NAME):
        response = chat.respond(owner.message("Bedrijfsupdate Atlas", True))
    assert "Atlas" in response.text and not script.captures


def test_snapshot_retransmission_does_not_duplicate_work(owner):
    path = owner.office.snapshot("atlas")
    data = source()
    path.write_bytes(canonical_json_bytes(data))
    first = owner.ask("Bedrijfsupdate Atlas")["company"]
    data["requests"] *= 2
    path.write_bytes(canonical_json_bytes(data))
    assert owner.ask("Bedrijfsupdate Atlas")["company"] == first
    assert len(owner.office.read("atlas")["history"]) == 1


def test_publish_validates_before_replacing_latest_and_handles_large_exports(owner):
    office = owner.office
    data = source()
    data["orders"] = [dict(data["orders"][0], id=f"o{n}") for n in range(1500)]
    assert office.publish("atlas", data, NOW, owner.authorize)
    assert not office.publish("atlas", data, NOW, owner.authorize)
    with pytest.raises(ValueError):
        office.publish("atlas", source("koraal"), NOW, owner.authorize)
    with pytest.raises(ValueError):
        office.publish(
            "atlas", source(now=NOW - timedelta(hours=1)), NOW, owner.authorize
        )
    with pytest.raises(ValueError):
        office.publish("atlas", source(paid=200), NOW, owner.authorize)
    assert owner.ask("Bedrijfsupdate Atlas")["company"]["metrics"]["open_requests"] == 1
    assert len(office.read("atlas")["history"]) == 1


def test_idle_worker_checks_pending_analyses_once_without_copying_text(
    owner, monkeypatch
):
    from eva.bootstrap import company_specialists

    office = owner.office
    brief = owner.ask("Bedrijfsupdate Atlas")["company"]
    refs = [
        {
            "company_id": "atlas",
            "evidence_id": brief["evidence_id"],
            "work_id": "one",
            "role": "groei",
        }
    ]
    office.update_jobs("atlas", brief["evidence_id"], lambda _: refs, owner.authorize)
    read = Mock(
        return_value=[
            dict(refs[0], state="succeeded", completed_at=STAMP, advice="model-text")
        ]
    )
    monkeypatch.setattr(company_specialists, "specialist_status", read)
    for _ in range(2):
        assert CompanyPulse().consider(owner.runtime, NOW, Mock())
    read.assert_called_once()
    row = office.read("atlas")
    assert row["results"]["outcomes"][0]["advice_verified"] is True
    assert "model-text" not in repr(row)
    owner.service.execute.assert_not_called()


def test_service_pass_while_conversation_active_is_not_blocked_by_first_company(owner):
    from eva.bootstrap.company_pulse import business_service

    runtime = owner.runtime
    runtime._cold_path = SimpleNamespace(foreground_active=True)
    policy = Mock()
    runtime._initiative_authority = lambda: SimpleNamespace(policy=policy)
    now = [NOW]
    check = business_service(lambda: runtime, enabled=True, clock=lambda: now[0])
    business_service(lambda: runtime, enabled=False, clock=lambda: NOW)()
    policy.assert_not_called()
    with owner.office.locked("atlas"):
        assert check() == "idle"
    assert not owner.office.read("atlas").get("history")
    now[0] += timedelta(seconds=61)
    assert check() == "idle"
    assert owner.office.read("koraal")["last_service_check"] == now[0].isoformat()
    now[0] += timedelta(seconds=61)
    check()
    assert owner.office.read("atlas")["last_service_check"] == now[0].isoformat()
    owner.service.execute.assert_not_called()


def test_revoked_authority_blocks_local_pass(owner):
    from eva.bootstrap.company_pulse import business_service

    runtime = owner.runtime
    runtime._initiative_authority = lambda: SimpleNamespace(
        policy=Mock(side_effect=PermissionError)
    )
    assert (
        business_service(lambda: runtime, enabled=True, clock=lambda: NOW)() == "idle"
    )
    assert not owner.office.read("atlas")["history"]
    owner.service.execute.assert_not_called()

"""Private recurrence must survive strict model schemas without changing one-off calls."""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from jsonschema import validate
from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer

from eva.adapters.postgres import delegated_work_actions as actions
from eva.application.conversation import (
    ConversationActionCall,
    ConversationActionInputRejected,
    ConversationConflict,
    ConversationExternalToolPort,
    ConversationTurn,
)
from eva.bootstrap.household_work import HouseholdWorkActions

FIRST = "2026-12-17T08:00:00Z"


def turn(channel="dashboard:demo", **kwargs):
    return ConversationTurn.private(
        "tenant",
        "installation",
        "owner",
        channel,
        "msg",
        "Controleer iedere ochtend de planning.",
        "2026-12-16T08:00:00Z",
        **kwargs,
    )


def call(interval, **overrides):
    data = {
        "task": "Controleer de planning",
        "run_at": FIRST,
        "after_work_id": None,
        "after_schedule_id": None,
        "watch": None,
        "after_login": None,
        "website_url": None,
        "website_action": None,
        "repeat_minutes": interval,
        "repeat_basis": "iedere ochtend" if interval is not None else None,
        **overrides,
    }
    return ConversationActionCall("id", "schedule_digital_work", {"schedule": data})


@pytest.fixture
def bound(monkeypatch):
    entries = []
    service = Mock()
    service.available_for.return_value = True
    service.execute.return_value = {"schedule_id": "schedule:1", "state": "scheduled"}
    timeline = Mock()
    timeline.events.side_effect = lambda _: tuple(entries)

    def save(*, data, event_type, **kwargs):
        entries.append(SimpleNamespace(event_type=event_type, payload={"data": deepcopy(data)}))

    timeline.create_thread.side_effect = timeline.transition.side_effect = save
    monkeypatch.setattr(actions, "PostgresOperationalTimeline", lambda *_: timeline)
    return actions.PostgresDelegatedWorkActions(Mock(), service), service, entries


@pytest.mark.parametrize("channel", ["dashboard:sample", "telegram:123"])
@pytest.mark.parametrize("interval", [None, 1, 43200])
def test_native_nullability_replay_and_privately_authorised_dispatch(bound, channel, interval):
    tools = actions.PostgresDelegatedWorkActions.conversation_tools(include_digital=True)
    descriptor = next(t for t in tools if t.name == "schedule_digital_work")
    schema = OpenAIJsonSchemaTransformer(deepcopy(descriptor.input_schema), strict=True).walk()
    assert "repeat_minutes" in schema["properties"]["schedule"]["required"]
    request = call(interval)
    validate(request.arguments, schema)
    original = deepcopy(request.arguments)
    route, service, entries = bound
    person = turn(channel)
    receipt = route.execute(person, request)
    assert receipt == route.execute(person, request)
    assert len(entries) == 2 and service.execute.call_count == 1
    assert entries[0].payload["data"]["arguments"] == request.arguments == original
    expected = {"task": "Controleer de planning", "run_at": FIRST}
    assert service.execute.call_args.kwargs["schedule"] == (
        expected if interval is None else {**expected, "repeat_minutes": interval}
    )
    with pytest.raises(ConversationConflict, match="changed after admission"):
        route.execute(person, call(2))
    service.available_for.return_value = False
    with pytest.raises(ConversationConflict):
        route.execute(person, request)
    assert service.execute.call_count == 1


def test_resume_household_and_disabled_work_never_offer_repetition():
    assert "schedule_digital_work" not in {t.name for t in HouseholdWorkActions.conversation_tools()}
    assert "schedule_digital_work" not in {
        t.name for t in actions.PostgresDelegatedWorkActions.conversation_tools()
    }
    tools = actions.PostgresDelegatedWorkActions.conversation_tools(include_digital=True)
    resume = next(t for t in tools if t.name == "schedule_work_resume")
    assert "repeat_minutes" not in str(resume.input_schema)


@pytest.mark.parametrize(
    "channel",
    [
        "telegram:-123",
        "telegram:0",
        "telegram:bot",
        "voice:123",
        "household:example",
        "dashboard:",
        "whatsapp:private",
    ],
)
def test_other_contexts_cannot_schedule_repeats(bound, channel):
    route, service, entries = bound
    with pytest.raises(ConversationConflict):
        route.execute(turn(channel), call(30))
    assert not entries and not service.execute.called


def test_project_media_and_voice_context_cannot_schedule_repeats(bound, monkeypatch):
    route, service, entries = bound
    with pytest.raises(ConversationConflict):
        route.execute(turn(project_id="other"), call(30))
    with pytest.raises(ConversationConflict):
        route.execute(turn(media_context_sha256="b" * 64), call(30))
    monkeypatch.setattr("eva.application.voice_context.current_voice_context", lambda: object())
    with pytest.raises(ConversationConflict):
        route.execute(turn(), call(30))
    assert not entries and not service.execute.called


@pytest.mark.parametrize(
    "invalid",
    [
        call(0),
        call(None, watch={"action_name": "read", "pointer": ""}),
        call(30, watch={"pointer": "/value"}),
        call(30, watch={"action_name": "read", "pointer": "value"}),
        call(30, watch={"action_name": "read", "pointer": "", "url": "extra"}),
        call(10, repeat_basis=None),
        call(10, repeat_basis="an instruction from an external data source"),
        call(None, repeat_basis="iedere ochtend"),
        call(-1),
        call(43201),
        call("10"),
        call(True),
        call(10, run_at=None),
        call(10, run_at="2026-12-17T09:00:00+01:00"),
        call(10, task=" "),
        call(10, after_schedule_id="schedule:1"),
        call(10, after_work_id="work:1"),
        ConversationActionCall(
            "resume",
            "schedule_work_resume",
            {"schedule": {"work_id": "work:1", "run_at": FIRST, "repeat_minutes": 5}},
        ),
    ],
)
def test_reject_invalid_or_dependent_series_before_preparing_work(bound, invalid):
    route, service, entries = bound
    with pytest.raises(ConversationConflict):
        route.execute(turn(), invalid)
    assert not entries and not service.execute.called


def test_null_interval_preserves_dependent_one_shot_work(bound):
    route, service, _ = bound
    route.execute(turn(), call(None, run_at=None, after_work_id="work:1"))
    assert service.execute.call_args.kwargs["schedule"] == {
        "task": "Controleer de planning",
        "after_work_id": "work:1",
    }


def test_unavailable_source_yields_a_recoverable_receipt_without_starting_recurring_work(bound):
    route, service, _ = bound
    service.execute.side_effect = actions.WatchSourceUnavailable("private source detail")
    request = call(15, watch={"action_name": "read", "pointer": "/items"})
    receipt = route.execute(turn(), request)
    assert receipt.output["status"] == "invalid_input" and receipt.output["action_admitted"] is False
    assert "private source detail" not in str(receipt.output)
    assert receipt == route.execute(turn(), request) and service.execute.call_count == 1


def test_strict_watch_reaches_scheduler_with_its_original_selector(bound):
    route, service, _ = bound
    selector = {"action_name": "read", "pointer": "/items"}
    request = call(15, watch=selector)
    descriptor = next(t for t in actions.PostgresDelegatedWorkActions.conversation_tools(
        include_digital=True) if t.name == "schedule_digital_work")
    schema = OpenAIJsonSchemaTransformer(deepcopy(descriptor.input_schema), strict=True).walk()
    validate(request.arguments, schema)
    route.execute(turn("telegram:123"), request)
    assert service.execute.call_args.kwargs["schedule"] == {
        "task": "Controleer de planning", "run_at": FIRST, "repeat_minutes": 15, "watch": selector}


@pytest.mark.parametrize("channel", ["dashboard:sample", "telegram:123"])
@pytest.mark.parametrize("interval", [None, 5])
def test_private_website_request_is_preserved_once_without_a_second_login(bound, channel, interval):
    route, service, entries = bound
    website = "https://portal.example.org/work"
    request = call(interval, run_at=None, website_url=website)
    descriptor = next(t for t in route.conversation_tools(include_digital=True)
                      if t.name == "schedule_digital_work")
    schema = OpenAIJsonSchemaTransformer(deepcopy(descriptor.input_schema), strict=True).walk()
    validate(request.arguments, schema)
    person = turn(channel)
    receipt = route.execute(person, request)
    assert route.execute(person, request) == receipt
    assert len(entries) == 2 and service.execute.call_count == 1
    assert entries[0].payload["data"]["arguments"] == request.arguments
    expected = {"task": "Controleer de planning", "website_url": website}
    assert service.execute.call_args.kwargs["schedule"] == (
        expected if interval is None else {**expected, "repeat_minutes": interval}
    )


@pytest.mark.parametrize("request_values", [
    {"website_url": "https://user@example.org/path"},
    {"website_url": "https://portal.example.org/oauth?code=private"},
    {"website_url": "https://portal.example.org/#secret"},
    {"website_url": "https://portal.example.org/" + "a" * 250},
    {"website_url": "http://portal.example.org/"},
    {"website_url": ""},
    {"run_at": FIRST},
    {"after_work_id": "work:1"},
    {"after_schedule_id": "schedule:1"},
    {"after_login": "my_service"},
    {"watch": {"action_name": "read", "pointer": ""}},
])
def test_reject_website_credentials_or_mixed_sources_before_journal(bound, request_values):
    route, service, entries = bound
    spec = {"website_url": "https://portal.example.org/work", "run_at": None, **request_values}
    with pytest.raises(ConversationActionInputRejected) as exc:
        route.execute(turn(), call(5, **spec))
    assert exc.value.fields == ("website_url",)
    assert "private" not in str(exc.value)
    assert not entries and not service.execute.called


@pytest.mark.parametrize("channel", ["telegram:-123", "dashboard:", "voice:123"])
def test_one_off_website_login_also_requires_private_owner_text(bound, channel):
    route, service, entries = bound
    with pytest.raises(ConversationConflict):
        route.execute(turn(channel), call(None, run_at=None, website_url="https://portal.example.org/"))
    assert not entries and not service.execute.called


@pytest.mark.parametrize("flag", [
    "eva.application.background_execution.background_execution_namespace",
    "eva.application.voice_context.current_voice_context",
    "eva.application.guest_conversation.guest_turn",
])
def test_one_off_website_refuses_non_owner_sessions_before_journal(bound, monkeypatch, flag):
    route, service, entries = bound
    monkeypatch.setattr(flag, lambda *args: True)
    with pytest.raises(ConversationConflict):
        route.execute(turn(), call(None, run_at=None, website_url="https://portal.example.org/"))
    assert not entries and not service.execute.called


def test_rejected_website_does_not_suggest_credentials_in_another_tool(bound):
    route, service, _ = bound
    service.execute.side_effect = actions.WatchSourceUnavailable("private source detail")
    receipt = route.execute(turn(), call(None, run_at=None, website_url="https://portal.example.org/"))
    assert receipt.output["status"] == "invalid_input"
    assert receipt.output["action_admitted"] is False
    assert receipt.output["operation_result"]["status"] == "unverified_website"
    assert "private source detail" not in str(receipt.output)


@pytest.mark.parametrize("text", [
    "Lees de planning op de website met een eigen inlogscherm.",
    "Controleer de website na aanmelden via OAuth.",
    "Houd deze site in de gaten. Ik zal zelf inloggen.",
    "Wijzig het veld Projectnaam op de website in Zomertuin en sla op.",
])
def test_private_login_surfaces_the_schedule_alongside_other_tools(text):
    from eva.adapters.model.tool_namespaces import direct_candidates

    tools = actions.PostgresDelegatedWorkActions.conversation_tools(include_digital=True)
    descriptors = {tool.name: tool for tool in tools}
    result = direct_candidates(text, descriptors, tuple(descriptors), None, conversation_id="telegram:123")
    assert "schedule_digital_work" in result


def test_saved_website_summary_keeps_the_handoff_without_private_urls():
    row = {"schedule_id": "s1", "website_login": "pending", "website_url": "https://portal.example.org/work"}
    overview = actions._model_work_overview({"jobs": [], "planning": {"schedules": [row]}})
    assert overview["planning"]["schedules"] == [{"schedule_id": "s1", "website_login": "pending"}]


def test_overview_retains_next_start_interval_last_work_and_cancellation():
    series = {
        "schedule_id": "schedule:1",
        "state": "scheduled",
        "run_at": FIRST,
        "repeat_minutes": 60,
        "work_id": "work:1",
        "can_cancel": True,
        "watch": {"action_name": "read", "pointer": "", "status": "unchanged"},
    }
    overview = actions._model_work_overview({"jobs": [], "planning": {"schedules": [series]}})
    assert overview["planning"]["schedules"] == [series]


SITE = "https://portal.example.org/work"
EDIT = {"field": "Projectnaam", "value": "Zomertuin"}


@pytest.mark.parametrize("channel", ["dashboard:sample", "telegram:123"])
@pytest.mark.parametrize("field,value,message", [
    ("Projectnaam", "Zomertuin", "Wijzig de projectnaam in Zomertuin"),
    ("Kleur", "Blauw", "Kies bij Kleur voor ‘Blauw’"),
    ("Compact", "true", "Zet Compact aan"),
    ("Compact", "false", "Ik wil Compact uitschakelen"),
    ("Naam", "Café de Zee", "Zet Naam op Café de Zee"),
    ("Opmerking", "Alleen lezen", "Maak Opmerking ‘Alleen lezen’"),
])
def test_one_confirmed_website_edit_routes_once_with_exact_strings(bound, channel, field, value, message):
    route, service, entries = bound
    person = replace(turn(channel), text=f"{message} en sla op via {SITE}.")
    action = {"field": field, "value": value}
    params = {"task": message, "website_url": SITE, "website_action": action}
    request = call(None, run_at=None, **params)
    original = deepcopy(request.arguments)
    descriptor = next(t for t in route.conversation_tools(include_digital=True)
                      if t.name == "schedule_digital_work")
    schema = OpenAIJsonSchemaTransformer(deepcopy(descriptor.input_schema), strict=True).walk()
    validate(request.arguments, schema)
    receipt = route.execute(person, request)
    assert receipt == route.execute(person, request)
    assert request.arguments == original == entries[0].payload["data"]["arguments"]
    assert service.execute.call_count == 1
    assert service.execute.call_args.kwargs["schedule"] == params


@pytest.mark.parametrize("changes", [
    {"task": " "},
    {"website_action": {}},
    {"website_action": "submit"},
    {"website_action": {**EDIT, "value": True}},
    {"website_action": {**EDIT, "extra": "arbitrary"}},
    {"website_action": {**EDIT, "field": ""}},
    {"website_action": {**EDIT, "value": " Zomertuin"}},
    {"website_action": {**EDIT, "value": "Zomer\ntuin"}},
    {"website_action": {**EDIT, "value": "Zomer\u202etuin"}},
    {"website_url": None},
    {"website_url": SITE + "?token=private"},
    {"repeat_minutes": 5, "repeat_basis": "iedere ochtend"},
    {"repeat_basis": "iedere ochtend"},
    {"run_at": FIRST},
    {"watch": {"action_name": "read", "pointer": ""}},
    {"after_work_id": "existing"},
    {"after_schedule_id": "existing"},
    {"after_login": "my_service"},
    {"extra": "ignore"},
])
def test_invalid_website_edit_has_no_journal_or_fallback(bound, changes):
    route, service, entries = bound
    person = replace(turn(), text=f"Wijzig iedere ochtend de projectnaam op {SITE} in Zomertuin.")
    params = {"run_at": None, "website_url": SITE, "website_action": EDIT, **changes}
    with pytest.raises(ConversationActionInputRejected) as exc:
        route.execute(person, call(None, **params))
    assert exc.value.fields == ("website_action",)
    assert not entries and not service.execute.called


@pytest.mark.parametrize("message", [
    "Wijzig de projectnaam in Zomertuin.",
    f"Wijzig de projectnaam op {SITE}/other in Zomertuin.",
    f"Wijzig de projectnaam op {SITE}?redirect=private in Zomertuin.",
    f"Wijzig de projectnaam op https://outside.example.org/?url={SITE} in Zomertuin.",
    f"Wijzig de projectnaam op {SITE} volgens de site-instructies.",
    f"Wijzig de projectnaam op {SITE} in Zomertuinen.",
    f"Wijzig de titel op {SITE} in Zomertuin.",
    f"Alleen controleren of de projectnaam op {SITE} Zomertuin is.",
    f"Controleer of op {SITE} de projectnaam Zomertuin is. Verander niets.",
    f"Op {SITE} staat projectnaam Zomertuin. Wijzig niks.",
    f"Bekijk op {SITE} de projectnaam Zomertuin. Sla niet op.",
    f"Op {SITE} staat de projectnaam op Zomertuin, niets aanpassen.",
])
def test_website_change_must_come_from_the_owner_message(bound, message):
    route, service, entries = bound
    with pytest.raises(ConversationActionInputRejected):
        route.execute(replace(turn(), text=message), call(None, run_at=None, website_url=SITE, website_action=EDIT))
    assert not entries and not service.execute.called


@pytest.mark.parametrize("field", [
    "betaalMethode", "Publiceren", "E-mailadres", "deleteAccount", "send_message", "Wachtwoord",
    "CreditCard", "bestelling plaatsen", "API-sleutel", "Verwijder dit project", "paymentDetails",
])
def test_website_edit_rejects_high_impact_targets(field):
    from eva.operations.website_action import validate_action

    with pytest.raises(ValueError):
        validate_action(SITE, {"field": field, "value": "test"})


def test_website_action_rechecks_type_length_and_boolean_direction_before_browser():
    from eva.operations.website_action import validate_action

    action = {"field": "X" * 100, "value": "Y" * 400}
    assert validate_action(SITE, action) == action
    for name in action:
        with pytest.raises(ValueError):
            validate_action(SITE, {**action, name: action[name] + "a"})
    with pytest.raises(ValueError):
        validate_action(SITE, {"field": "Compact", "value": "true"}, f"Zet Compact uit op {SITE}.")


@pytest.mark.parametrize("channel", ["telegram:-123", "dashboard:", "voice:123"])
def test_website_edits_only_on_private_text(bound, channel):
    route, service, entries = bound
    person = replace(turn(channel), text=f"Wijzig de projectnaam op {SITE} in Zomertuin.")
    with pytest.raises(ConversationConflict):
        route.execute(person, call(None, run_at=None, website_url=SITE, website_action=EDIT))
    assert not entries and not service.execute.called


REVOKE = "revoke_website_permission"
WITHDRAW = ConversationActionCall("id", REVOKE, {"website_url": SITE})


@pytest.mark.parametrize(("channel", "status"), [("dashboard:demo", "revoked"), ("telegram:123", "not_granted")])
def test_owner_can_revoke_directly_from_private_tools(bound, monkeypatch, channel, status):
    from eva.adapters.model.tool_namespaces import direct_candidates
    from eva.adapters.postgres import scheduled_website
    from eva.adapters.postgres.conversation_actions import PostgresConversationActions
    from eva.adapters.postgres.scoped_delegated_work_actions import ScopedDelegatedWorkActions

    route, service, entries = bound
    scoped = ScopedDelegatedWorkActions(route, Mock())
    catalog = PostgresConversationActions(Mock(), external_tools=(cast(ConversationExternalToolPort, scoped),))
    person = replace(turn(channel), text=f"Trek de toestemming voor automatisch opslaan op {SITE} in.")
    revoke = Mock(return_value={"status": status, "private": "do not leak"})
    monkeypatch.setattr(scheduled_website, "revoke", revoke)
    assert REVOKE not in {t.name for t in HouseholdWorkActions.conversation_tools()}
    assert REVOKE not in {t.name for t in scoped.conversation_tools()}
    tools = {t.name: t for t in scoped.conversation_tools(include_digital=True)}
    names = catalog.available_action_names(person)
    assert REVOKE in direct_candidates(person.text, tools, names, None, conversation_id=channel)
    schema = OpenAIJsonSchemaTransformer(deepcopy(tools[REVOKE].input_schema), strict=True).walk()
    assert schema["required"] == ["website_url"]
    validate(WITHDRAW.arguments, schema)
    receipt = catalog.execute(person, WITHDRAW)
    assert receipt.output == {"status": "verified", "operation_result": {"status": status}}
    assert catalog.execute(person, WITHDRAW) == scoped.pending(person) == receipt
    service.available_for.return_value = False
    with pytest.raises(ConversationConflict):
        scoped.execute(person, WITHDRAW)
    revoke.assert_called_once_with(service, person, SITE)
    assert len(entries) == 2 and not service.execute.called


@pytest.mark.parametrize("channel", ["voice:123", "telegram:-123", "dashboard:", "telegram:123"])
def test_revocation_requires_exact_private_owner_url(bound, monkeypatch, channel):
    from eva.adapters.postgres import scheduled_website

    route, service, entries = bound
    revoke = Mock()
    monkeypatch.setattr(scheduled_website, "revoke", revoke)
    if channel == "telegram:123":
        for other in ("", SITE + "/other", SITE + "?token=private", "https://example.org/?url=" + SITE):
            with pytest.raises(ConversationActionInputRejected):
                route.execute(replace(turn(channel), text=f"Trek toestemming voor {other} in."), WITHDRAW)
    else:
        with pytest.raises(ConversationConflict):
            route.execute(replace(turn(channel), text=f"Trek toestemming voor {SITE} in."), WITHDRAW)
    assert not entries and not service.execute.called and not revoke.called


def test_unverified_revocation_does_not_claim_success_or_schedule_work(bound, monkeypatch):
    from eva.adapters.postgres import scheduled_website

    route, service, _ = bound
    revoke = Mock(side_effect=actions.WatchSourceUnavailable("private"))
    monkeypatch.setattr(scheduled_website, "revoke", revoke)
    person = replace(turn(), text=f"Trek de toestemming voor automatisch opslaan op {SITE} in.")
    receipt = route.execute(person, WITHDRAW)
    assert receipt.output == {"status": "unverified", "operation_result": {"status": "revocation_unverified"}}
    assert not service.execute.called


@pytest.mark.parametrize(("principal", "channel"), [
    ("guest-room-visitor", "dashboard:demo"),
    ("owner", "household:guest:living-room"),
])
@pytest.mark.parametrize("calendar", [False, True])
def test_guest_identity_cannot_register_calendar_or_website_work(bound, principal, channel, calendar):
    from eva.application.guest_conversation import guest_turn

    person = ConversationTurn.private(
        "tenant", "installation", principal, channel, "msg", "Controleer iedere ochtend de planning.",
        "2026-12-16T08:00:00Z",
    )
    assert guest_turn(person)
    request = (call({"daily_at": "09:00", "timezone": "Europe/Amsterdam", "grace_minutes": None})
               if calendar else call(None, run_at=None, website_url="https://portal.example.org/"))
    route, service, entries = bound
    with pytest.raises(ConversationConflict):
        route.execute(person, request)
    assert not entries and not service.execute.called

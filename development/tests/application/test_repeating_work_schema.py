"""Private recurrence must survive strict model schemas without changing one-off calls."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from jsonschema import validate
from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer

from eva.adapters.postgres import delegated_work_actions as actions
from eva.application.conversation import (
    ConversationActionCall,
    ConversationConflict,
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

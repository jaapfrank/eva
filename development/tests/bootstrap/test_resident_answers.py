"""Source-backed private answers must travel through admission, stop and commit."""
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application.conversation import ConversationModelUsage, ConversationTurn
from eva.providers.smart_home_fast_actions import SmartHomeFastActions
from tests.bootstrap.test_native_dialogue import ANSWER, DURABLE, TURN, case  # noqa: F401


def member(name, role="gezin", **fields):
    return dict(member_id=name.lower(), display_name=name, role=role, status="active", **fields)


@pytest.fixture
def home(case, monkeypatch):
    state = {"contract": "EvaHouseholdHeadState/v1", "eva_profile": {"display_name": "Elly"}, "members": [
        member("Pip", "gezinshoofd", principal_id="owner", principal_binding_id="local", telegram_user_id=101),
        member("Ben", principal_id="partner", principal_binding_id="b"), member("Kim", "gast", principal_id="guest")]}
    store = Mock()
    store.state_file.read_bytes.side_effect = lambda: json.dumps(state).encode()
    reader = case.runtime.private_person_memory_sources.return_value
    reader._owner, reader._binding = "owner", "local"
    reader._private_channels.side_effect = lambda turn: (
        turn.tenant_id == TURN.tenant_id and turn.installation_id == TURN.installation_id
        and turn.principal_id == reader._owner
        and turn.conversation_id in ("dashboard:" + reader._binding, "voice:room:owner", "telegram:101")
    )
    monkeypatch.setattr("eva.application.household_head_settings.HouseholdHeadSettings", lambda: store)
    tool = Mock(spec=SmartHomeFastActions)
    tool._ha = SimpleNamespace(api_enabled=True)
    tool.resident_home_town.return_value = "Assen"
    case.runtime._conversation_actions._step_tools.return_value = [tool]
    return SimpleNamespace(tool=tool, store=store, people=state["members"], reader=reader, state=state)


@pytest.mark.parametrize("channel,words,expected", [
    ("dashboard:local", "Wat is onze woonplaats? Geef alleen de plaatsnaam.", "Assen"),
    ("telegram:101", "Waar woon ik?", "Je woont in Assen."),
    ("dashboard:local", "Wat is mijn naam? Noem alleen mijn naam.", "Pip"),
    ("voice:room:owner", "Hoe heet je?", "Ik heet Elly."),
    ("dashboard:local", "Wie zitten er in ons gezin? Alleen namen.", "Pip en Ben"),
])
def test_local_source_without_history_or_provider(case, home, channel, words, expected):
    turn = replace(TURN, conversation_id=channel, text=words)
    reply = case.run(turn)
    assert reply.text == expected
    assert reply.provider == ("core:home-zone" if "Assen" in expected else "core:resident-profile")
    assert reply.model_usage == ConversationModelUsage("measured", 0, 0, 0, 0)
    case.journal.admit.assert_called_once_with(turn)
    case.journal.ensure_running.assert_called_once_with(turn)
    case.journal.commit_reply.assert_called_once_with(turn, reply)
    case.journal.recent.assert_not_called()
    case.model.assert_not_called()
    case.journal.committed_reply.return_value = reply
    assert case.run(turn) == reply
    case.journal.commit_reply.assert_called_once()


def test_explicit_member_then_head_before_live_zone(case, home):
    home.reader._owner, home.reader._binding = "partner", "b"
    home.people[0]["home_location"] = "Delft"
    home.people[1]["home_location"] = "Almere"
    turn = ConversationTurn.private("tenant", "fixture", "partner", "dashboard:b", "request",
                                    "Waar woon ik?", TURN.occurred_at)
    assert case.run(turn).text == "Je woont in Almere."
    assert case.run(replace(turn, text="Waar wonen wij?")).text == "Jullie wonen in Delft."
    home.tool.resident_home_town.assert_not_called()


@pytest.mark.parametrize("condition", ["unbound", "unknown", "paused", "duplicate", "changed",
                                       "mismatch", "guest", "action", "unavailable", "multiple",
                                       "project", "retry", "missing", "ambiguous", "invalid", "wrong_id", "voice", "dash", "scope"])
def test_uncertain_sources_and_context_do_not_answer_locally(case, home, condition):
    turn = replace(TURN, text="Waar wonen we?")
    if condition == "unbound":
        turn = replace(turn, text="[Vorige zin niet gekoppeld aan deze spreker] Waar wonen we?")
    if condition == "unknown":
        turn = replace(turn, conversation_id="dashboard:local")
        home.people[0]["principal_id"] = "different"
    if condition == "paused":
        home.people[0]["status"] = "paused"
    if condition == "duplicate":
        home.people.append(home.people[0].copy())
    if condition == "changed":
        home.store.state_file.read_bytes.side_effect = [json.dumps(home.state).encode(), b"{}"]
    if condition == "mismatch":
        turn = replace(turn, conversation_id="telegram:102")
    if condition == "guest":
        home.people[0]["role"] = "gast"
    if condition == "action":
        turn = replace(turn, text="Waar wonen we? Zet ook de lamp aan.")
    if condition == "unavailable":
        home.tool.resident_home_town.return_value = ""
    if condition == "multiple":
        case.runtime._conversation_actions._step_tools.return_value = [home.tool, home.tool]
    if condition == "project":
        turn = replace(turn, project_id="project")
    if condition == "retry":
        case.journal.model_usage.return_value = DURABLE
    if condition == "missing":
        home.store.state_file.read_bytes.side_effect = FileNotFoundError()
    if condition == "invalid":
        home.store.state_file.read_bytes.side_effect = [b"{not json"]
    if condition == "wrong_id":
        home.people[0]["principal_binding_id"] = "unrelated"
    if condition == "voice":
        turn = replace(turn, conversation_id="voice:room:unrelated")
    if condition == "dash":
        turn = replace(turn, conversation_id="dashboard:unrelated")
    if condition == "scope":
        turn = replace(turn, installation_id="other")
    if condition == "ambiguous":
        home.people[1]["display_name"] = "Pip"
        turn = replace(turn, text="Wie horen bij ons gezin?")
    assert case.run(turn) == ANSWER
    case.model.assert_called_once()


def test_bound_profile_never_falls_back_to_first_head_on_dashboard():
    from eva.application.household_head_settings import engine
    native = engine()
    state = native.household_default(101, TURN.occurred_at)
    head = state["members"][0]
    head.update(principal_id="owner", principal_binding_id="local", home_location="Delft")

    def profile(person, channel):
        return native.household_context(state, person, channel, 101, True)

    assert profile("owner", "dashboard:local")["home_location"] == "Delft"
    for person, channel in [("other", "dashboard:local"), ("owner", "dashboard:other"),
                            ("telegram:101", "dashboard:local")]:
        result = profile(person, channel)
        assert not result["member_id"] and result["speaker_role"] == "gast"
        assert not result["home_location"] and "Delft" not in result["self_context_note"]

"""A real conversation and provider registry with isolated model and device I/O."""
from copy import copy
from dataclasses import replace
from typing import Any

import pytest

from eva.application.conversation import ConversationActionCall as Call, ConversationActionReceipt as Receipt, LivingConversation
from eva.application.model_routing import ASTRA, request_effort
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE
from tests.application.test_contact_model import IDENTITY, turn
from tests.application.test_conversation import _Memory
from tests.application.test_spoken_house_lights import scenario
from tests.model.test_pydantic_conversation_model import _phase_transport_adapter


@pytest.mark.parametrize("text,expected", [
    ("Goedemorgen!", "low"), ("Zet de bureaulamp aan", "low"),
    ("Analyseer waarom het steeds misgaat.", "high"),
    ("Vergelijk deze plannen en onderbouw je keuze.", "high"),
    ("Doe uitgebreid onderzoek naar de oorzaak.", "max"),
    ("Bedankt!\n[Eerder in dit lopende spraakgesprek: doe uitgebreid onderzoek]", "low"),
])
def test_model_sent_to_subscription(tmp_path, monkeypatch, text, expected):
    from eva.application import model_routing

    classified = []
    def classify(*args):
        classified.append(args[0])
        return request_effort(*args)
    monkeypatch.setattr(model_routing, "request_effort", classify)
    work, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Prima!",))])
    work._model, work._reasoning_effort = ASTRA, "high"
    contact = copy(work)
    contact._reasoning_effort = "low"
    LivingConversation(_Memory(), work, IDENTITY, contact_model=contact).respond(turn(text=text))
    assert len(requests) == 1 and requests[0]["model"] == ASTRA
    assert requests[0]["reasoning"]["effort"] == expected
    assert classified == [text]
    assert work._reasoning_effort == "high" and contact._reasoning_effort == "low"


def test_repair_escalation_is_not_sticky():
    fail = Receipt(Call("x", "tool", {}), {"status": "target_not_found"})
    assert request_effort("Doe het", fail) == "high"
    assert request_effort("Doe het", fail, (fail,)) == "max"
    assert request_effort("Hallo") == "low"


@pytest.mark.parametrize("text,expected", [
    ("Doe een grondige analyse", "max"),
    ("THOROUGH research", "max"),
    ("ſecurity audit", "max"),
    ("Can you analyse these results?", "high"),
    ("Zoek de oorzaak uit waarom dit fout gaat", "high"),
    ("trade-offs", "high"),
    ("éonderzoek", "low"),
    ("goed " * 79, "low"),
    ("goed " * 80, "high"),
])
def test_effort_preserves_unicode_boundaries_and_whole_request_rules(text, expected):
    assert request_effort(text) == expected


def test_effort_ignores_screen_and_speaker_instructions():
    from eva.operations.display_speech import screen_prompt

    prefix = "[Stemherkenning: geverifieerde spreker is Onderzoek (83% stemmatch)] "
    assert request_effort(screen_prompt(prefix + "Hallo", "Hallo")) == "low"
    assert request_effort(screen_prompt(prefix + "Deep research", "Deep research")) == "max"


def test_effort_is_scoped_to_the_same_turn_and_receipts(monkeypatch):
    from types import SimpleNamespace
    from eva.application import model_routing as routing

    model = SimpleNamespace(_model=ASTRA, _reasoning_effort="medium")
    question = turn(text="Hallo")
    fail = Receipt(Call("x", "tool", {}), {"status": "conflict"})
    prior = [fail]
    calls = []
    def classify(*args):
        calls.append(args)
        return request_effort(*args)
    monkeypatch.setattr(routing, "request_effort", classify)
    with routing.scoped_effort(question, None, prior, "high"):
        assert routing.for_request(model, question, None, tuple(prior))._reasoning_effort == "high"
        assert not calls
        assert routing.for_request(model, question, fail, prior)._reasoning_effort == "max"
        assert routing.for_request(model, question, None, ()) is model
        assert routing.for_request(model, replace(question, text="Hallo"), None, prior)._reasoning_effort == "high"
        assert len(calls) == 3
    assert routing.for_request(model, question, None, prior)._reasoning_effort == "high"
    assert len(calls) == 4
    assert routing.contact_effort(SimpleNamespace(_model="other"), question, fail, prior) is None
    assert len(calls) == 4
    assert model._reasoning_effort == "medium"


@pytest.mark.parametrize("floor,effort,expected", [
    ("medium", "low", "medium"), ("high", "low", "high"), ("xhigh", "high", "xhigh"),
    ("xhigh", "max", "max"), ("max", "high", "max"), ("medium", "high", "high"),
])
def test_work_effort_floor_is_immutable(floor, effort, expected):
    from types import SimpleNamespace
    from eva.application.model_routing import for_request

    model = SimpleNamespace(_model=ASTRA, _reasoning_effort=floor)
    scoped = for_request(model, turn(), None, (), effort)
    assert scoped._reasoning_effort == expected
    assert model._reasoning_effort == floor


def home(monkeypatch, tmp_path):
    tmp_path.chmod(0o700)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    flow, provider, _, _, model = scenario(monkeypatch)
    rows: list[dict[str, Any]] = [
        {"entity_id": "light.desk", "state": "on", "attributes": {"friendly_name": "Bureaulamp"}}]
    posts = []
    def request(method, path, body=None):
        if method == "POST":
            assert body is not None
            posts.append((path, body))
            for row in rows:
                if row["entity_id"] in body["entity_id"]:
                    row["state"] = "off"
            return []
        return rows[0] if path.startswith("/api/states/") else rows
    monkeypatch.setattr(provider, "_ha_request", request)
    def answer(t, ctx):
        if ctx.get("completed_action") and ctx["completed_action"].output["status"] == "verified":
            return "Uit."
        return Call("chosen", SMART_HOME_LIVE.name, {
            "operation": "control_lights", "target": rows[0]["entity_id"], "state": "off"})
    monkeypatch.setattr(model, "choose", answer)
    return flow, provider, model, posts, rows


def command(message="one", text="Zet de bureaulamp uit."):
    return turn(message=message, principal="tester", text=text)


def test_verified_control_survives_restart_but_never_caches_a_result(monkeypatch, tmp_path):
    flow, provider, model, posts, rows = home(monkeypatch, tmp_path)
    flow.respond(command())
    assert len(posts) == 1 and model.calls
    contents = (tmp_path / "verified-controls-v1.json").read_text()
    assert "tester" not in contents and "bureaulamp" not in contents.lower()
    flow, provider, model, posts, rows = home(monkeypatch, tmp_path)
    result = flow.respond(command("two", "Zet de bureaulamp uit!"))
    assert not model.calls and len(posts) == 1
    assert result.text == "Bureaulamp staat uit."
    assert posts[0][1] == {"entity_id": ["light.desk"]}
    assert provider.explicit_action(turn(principal="guest", text=command().text)) is None
    assert provider.explicit_action(replace(command(), installation_id="another")) is None
    assert provider.explicit_action(replace(command(), project_id="other")) is None
    for other in ("Zet de bureaulamp aan", "Zet de bureaulamp niet uit", "Zet de bureaulamp uit over 5 min"):
        assert provider.explicit_action(command(text=other)) is None


def test_stale_binding_uses_model_once_and_installs_new_verified_route(monkeypatch, tmp_path):
    flow, provider, model, posts, rows = home(monkeypatch, tmp_path)
    flow.respond(command())
    rows[0].update(entity_id="light.replaced", state="on")
    posts.clear()
    model.calls.clear()
    flow.respond(command("two"))
    assert len(posts) == 1 and posts[0][1] == {"entity_id": ["light.replaced"]}
    assert model.calls[0][1]["completed_action"].output["action_admitted"] is False
    saved = provider.explicit_action(command("three"))
    assert saved is not None and saved.arguments["target"] == "light.replaced"
    rows[0]["state"] = "on"
    model.calls.clear()
    flow.respond(command("three"))
    assert not model.calls and len(posts) == 2


def test_lost_reply_does_not_dispatch_again(monkeypatch, tmp_path):
    flow, provider, model, posts, rows = home(monkeypatch, tmp_path)
    flow.respond(command())
    rows[0]["state"] = "on"
    model.calls.clear()
    def timeout(method, path, body=None):
        if method == "POST":
            posts.append((path, body))
            raise TimeoutError
        return rows[0] if path.startswith("/api/states/") else rows
    monkeypatch.setattr(provider, "_ha_request", timeout)
    result = flow.respond(command("two"))
    assert not model.calls and len(posts) == 2 and "bevestigen" in result.text


def test_room_preflight_failure_reaches_work_model_without_first_write(monkeypatch):
    from eva.providers import house_lights
    flow, _, posts, _, model = scenario(monkeypatch)
    def unavailable(*_):
        raise TimeoutError()
    monkeypatch.setattr(house_lights, "ordinary_lights", unavailable)
    flow.respond(command(text="Zet alle lampen in de keuken uit."))
    assert not posts and len(model.calls) == 1
    ctx = model.calls[0][1]
    assert ctx["completed_action"].output["action_admitted"] is False
    assert SMART_HOME_LIVE.name in ctx["available_actions"]


@pytest.mark.parametrize("operation,question,eid,label,attributes,arguments,reply", [
    ("control_media", "Zet Sonos op 35 procent", "media_player.sonos", "Sonos", {"volume_level": .35},
     {"media_action": "volume_set", "volume_pct": 35}, "35 procent"),
    ("set_climate", "Zet de verwarming op 20 graden", "climate.home", "Verwarming", {"temperature": 20},
     {"temperature_c": 20}, "20 graden"),
    ("read_status", "Staat de bureaulamp aan?", "light.desk", "Bureaulamp", {}, {}, "staat uit"),
    ("read_climate", "Hoe warm is de keuken?", "sensor.temp", "Keuken",
     {"unit_of_measurement": "°C", "device_class": "temperature"}, {}, "18 graden"),
])
def test_use_live_value_and_current_permissions(monkeypatch, tmp_path, operation, question, eid, label,
                                                attributes, arguments, reply):
    flow, provider, model, _, rows = home(monkeypatch, tmp_path)
    rows[0] = {"entity_id": eid, "state": "21" if eid.startswith("sensor.") else "on",
               "attributes": {"friendly_name": label, **attributes}}
    calls = []

    def request(method, path, body=None):
        calls.append(method)
        return rows[0] if path.startswith("/api/states/") else rows

    def choose(_turn, ctx):
        if ctx.get("completed_action"):
            return "Bevestigd."
        return Call("chosen", SMART_HOME_LIVE.name, {"operation": operation, "target": eid, **arguments})

    monkeypatch.setattr(provider, "_ha_request", request)
    monkeypatch.setattr(model, "choose", choose)
    flow.respond(command(text=question))
    if operation.startswith("read"):
        rows[0]["state"] = "18" if operation == "read_climate" else "off"
    model.calls.clear()
    calls.clear()
    result = flow.respond(command("two", question))
    assert reply in result.text and not model.calls and calls[0] == "GET"
    assert calls.count("POST") == int(not operation.startswith("read"))
    monkeypatch.setattr(provider, "_principal_in_allowlist", lambda _: False)
    assert provider.explicit_action(command("three", question)) is None


def test_storage_failure_does_not_break_a_verified_command(monkeypatch, tmp_path):
    flow, _, model, posts, _ = home(monkeypatch, tmp_path)
    (tmp_path / "verified-controls-v1.json").write_text("bad-format")
    result = flow.respond(command())
    assert result.text == "Uit." and len(posts) == 1 and model.calls


def test_stale_name_never_writes_to_old_entity(monkeypatch, tmp_path):
    flow, _, model, posts, rows = home(monkeypatch, tmp_path)
    flow.respond(command())
    rows[0]["attributes"]["friendly_name"] = "Ander apparaat"
    posts.clear()
    monkeypatch.setattr(model, "choose", lambda *_: "Welke lamp bedoel je?")
    flow.respond(command("two"))
    assert not posts and model.calls[-1][1]["completed_action"].output["action_admitted"] is False

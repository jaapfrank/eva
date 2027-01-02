"""A spoken request arrives through the real action registry. No external I/O."""
from hashlib import sha256
from typing import Never

import pytest
import sqlalchemy as sa

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.application.conversation import ConversationActionCall, ConversationStopped, LivingConversation
from eva.providers import house_lights
from eva.providers.home_assistant import HomeAssistantProviderSettings
from eva.providers.smart_home_fast_actions import SmartHomeFastActions, SMART_HOME_LIVE
from tests.application.test_contact_model import IDENTITY, Model, turn
from tests.application.test_conversation import _Memory

SPOKEN = ("[Stemherkenning: geverifieerde spreker is Tester (86% stemmatch)] "
          "Ja prima, eh bedankt. En wil je nu even alle lampen uit doen want we gaan slapen. Wat rustiger")


def _light(key, state, **attrs):
    return {"entity_id": "light." + key, "state": state, "attributes": attrs}


def scenario(monkeypatch, mode="normal"):
    def no_connection() -> Never:
        raise AssertionError("database request outside isolated fixture")

    settings = HomeAssistantProviderSettings(
        endpoint_url="http://fixture.invalid", credential="fixture", effects_enabled=True, effect_allowlist=(),
        effect_principal_sha256_allowlist=(sha256(b"tester").hexdigest(),), event_domains=("light",),
        api_enabled=True)
    provider = SmartHomeFastActions(settings)
    actions = PostgresConversationActions(sa.create_engine("sqlite://", creator=no_connection),
                                          external_tools=(provider,))
    monkeypatch.setattr(actions, "pending", lambda t: None)
    monkeypatch.setattr(actions, "active_context", lambda t: ())
    posts, reads = [], []
    lamps = [_light(str(i), "on" if i < 14 else "off") for i in range(43)]
    if mode == "offline":
        lamps.extend(_light(str(i), "unavailable") for i in range(43, 92))
    registered = {row["entity_id"] for row in lamps} | {"light.group"}
    lamps += [_light("group", "on", entity_id=["light.1", "light.2"]), _light("led_ring", "on"),
              {"entity_id": "switch.other", "state": "on"}]

    def request(method, path, body=None):
        if method == "POST":
            assert not posts
            posts.append((path, body))
            if mode not in {"unchanged", "missing"}:
                for row in lamps:
                    if row["entity_id"] in (body or {})["entity_id"]:
                        row["state"] = "off" if path.endswith("turn_off") else "on"
            if mode == "lost":
                raise TimeoutError
            return []
        assert method == "GET"
        reads.append(path)
        if mode == "missing" and posts:
            return []
        return lamps

    monkeypatch.setattr(house_lights, "ordinary_lights", lambda endpoint, token, room: registered)
    monkeypatch.setattr(provider, "_ha_request", request)
    model = Model(lambda t, context: "Gewone gespreksroute.")
    flow = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model)
    return flow, provider, posts, reads, model


@pytest.mark.parametrize("text", [
    "Doe de lampen in huis uit.", "Doe het licht in huis uit.",
    SPOKEN, "Zet alle lampen uit", "Alle lichten uit.", "Wil je even alle verlichting uitschakelen?",
    "Doe de lampen in het hele huis uit.", "Bedankt, kun jij alle lampen uitzetten?",
    "Doe alle lampen uit.\n[Eerder in dit lopende spraakgesprek: doe de lampen aan]",
])
def test_one_batch_one_confirmation_no_model(monkeypatch, text):
    flow, _, posts, reads, model = scenario(monkeypatch)
    result = flow.respond(turn(text=text, principal="tester"))
    assert not model.calls and result.model_usage.model_attempts == 0
    assert len(posts) == 1 and posts[0][0].endswith("turn_off")
    assert set(posts[0][1]["entity_id"]) == {f"light.{i}" for i in range(14)}
    assert len(reads) == 2 and result.text.startswith("Alle lampen zijn uit.")
    assert ("Slaap lekker." in result.text) == (text == SPOKEN)


def test_direct_command_keeps_unknown_usage_from_a_journal_without_event_evidence(monkeypatch):
    from unittest.mock import Mock

    from eva.application.conversation import ConversationModelUsage

    flow, _, posts, _, model = scenario(monkeypatch)
    journal = Mock()
    journal.model_usage.return_value = ConversationModelUsage.unmeasured()
    reply = flow.respond(turn(text=SPOKEN, principal="tester"), model_journal=journal)
    assert reply.model_usage == ConversationModelUsage.unmeasured()
    assert not model.calls and len(posts) == 1
    journal.begin_model_request.assert_not_called()


@pytest.mark.parametrize("mode", ["offline", "lost", "missing", "unchanged"])
def test_failed_dispatch_or_partial_inventory_never_repeats_a_write(monkeypatch, mode):
    flow, _, posts, reads, model = scenario(monkeypatch, mode)
    result = flow.respond(turn(text=SPOKEN, principal="tester"))
    assert len(posts) == 1 and len(reads) <= 3 and not model.calls
    assert "onderzoek" not in result.text
    if mode == "offline":
        assert "bereikbare" in result.text and "offline" in result.text
    elif mode == "lost":
        assert "Alle lampen zijn uit." in result.text
    else:
        assert "Alle lampen zijn uit." not in result.text and "Slaap lekker" not in result.text


@pytest.mark.parametrize("text", [
    "Je zet alle lampen uit.", "Doe de lampen uit", "Zijn alle lampen uit?", "Alle lampen aan?", "Wil je alle lampen niet uitdoen?",
    "Herinner me eraan om alle lampen uit te doen", "Zet alle lampen uit, behalve in de gang",
    "Doe alle lampen aan en zet de thermostaat uit", "Alle lampen uit in de keuken",
    "Ik zei: doe alle lampen uit", "Als ik naar bed ga, doe alle lampen uit",
    "Zet alle lampen uit zodra ik thuis ben", "Zet alle lampen aan, nee, laat maar",
    "Dank je.\n[Eerder in dit lopende spraakgesprek: alle lampen uit]",
    "Zeg tegen je collega dat hij alle lampen uit moet doen", "Zet alles uit",
    "Alle lampen uit over een uur", "Maak een knop voor alle lampen uit", "Doe alle lampen uit. Niet nu.",
])
def test_do_not_guess_or_discard_a_clause(monkeypatch, text):
    flow, _, posts, reads, model = scenario(monkeypatch)
    flow.respond(turn(text=text, principal="tester"))
    assert not posts and not reads and len(model.calls) == 1


def test_speaker_text_is_not_authority_and_model_cannot_broaden_scope(monkeypatch):
    flow, provider, posts, reads, model = scenario(monkeypatch)
    flow.respond(turn(text=SPOKEN, principal="visitor"))
    assert not posts and not reads and len(model.calls) == 1
    original = turn(text="Doe de keukenlamp uit", principal="tester")
    crafted = ConversationActionCall("model", SMART_HOME_LIVE.name, {
        "operation": "control_lights", "target": "alle lampen", "state": "off"})
    assert provider.execute(original, crafted).output["status"] == "ambiguous_target"
    assert not posts and not reads


def test_stop_precedes_any_dispatch(monkeypatch):
    flow, _, posts, reads, _ = scenario(monkeypatch)
    def stop(t, usage):
        raise ConversationStopped
    with pytest.raises(ConversationStopped):
        flow.respond(turn(text=SPOKEN, principal="tester"), before_step=stop)
    assert not posts and not reads


def test_switch_on_skips_lights_already_on(monkeypatch):
    flow, _, posts, _, model = scenario(monkeypatch)
    result = flow.respond(turn(text="Zet alle lampen aan.", principal="tester"))
    assert result.text == "Alle lampen zijn aan." and not model.calls
    assert len(posts) == 1 and len(posts[0][1]["entity_id"]) == 29


def test_speaker_metadata_does_not_make_simple_thanks_load_the_work_catalog():
    from eva.application.direct_contact import plain_social_contact
    label = "[Stemherkenning: geverifieerde spreker is Tester (90% stemmatch)] "
    assert plain_social_contact(turn(text=label + "Bedankt!"))
    assert not plain_social_contact(turn(text=label + "Bedankt! Doe alle lampen uit."))


def test_room_resolution_uses_real_registry_filter_and_checks_before_writing(monkeypatch):
    from contextlib import nullcontext
    from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter

    registry = house_lights.ordinary_lights
    flow, provider, posts, _, model = scenario(monkeypatch)
    monkeypatch.setattr(house_lights, "ordinary_lights", registry)
    monkeypatch.setattr(HomeAssistantAdminAdapter, "_session", lambda self, deadline: nullcontext(None))
    rooms = [{"area_id": "k", "name": "Keuken"}, {"area_id": "b", "name": "Bijkeuken"}]
    meta = [
        {"entity_id": "light.0", "device_id": "bulb"},
        {"entity_id": "light.1", "area_id": "b", "device_id": "bulb"},
        {"entity_id": "light.2", "area_id": "k", "platform": "light_group"},
        {"entity_id": "light.3", "area_id": "k", "entity_category": "config"},
        {"entity_id": "light.4", "area_id": "k", "hidden_by": "user"},
        {"entity_id": "light.5", "area_id": "k", "translation_key": "led_ring"},
        {"entity_id": "light.6", "area_id": "k"},
        {"entity_id": "switch.other", "area_id": "k"},
    ]
    monkeypatch.setattr(HomeAssistantAdminAdapter, "_command", lambda self, sock, index, key, deadline:
                        [rooms, [{"id": "bulb", "area_id": "k"}], meta][index - 1])
    read = provider._fetch_states
    monkeypatch.setattr(provider, "_fetch_states", lambda: [
        _light("6", "on", is_hue_group=True) if r["entity_id"] == "light.6" else r for r in read()])
    result = flow.respond(turn(text="Wil je de lampen in de keuken uitdoen?", principal="tester"))
    assert posts == [("/api/services/light/turn_off", {"entity_id": ["light.0"]})]
    assert not model.calls and "keuken" in result.text
    rooms.append({"area_id": "c", "name": "Keuken"})
    result = flow.respond(turn(message="2", text="Doe alle lampen in de keuken aan.", principal="tester"))
    assert len(posts) == 1 and "niets geschakeld" in result.text


def test_a_second_bulk_observation_invalidates_the_first(monkeypatch):
    monkeypatch.setattr(house_lights.time, "sleep", lambda s: None)
    lamp_ids = {f"light.{n}" for n in range(5)}
    before = [_light(str(n), "on") for n in range(5)]
    snapshots = iter([[_light(str(i), "off" if i == 0 else "on") for i in range(5)],
                      [_light(str(i), "on" if i == 0 else "off") for i in range(5)]])
    receipt = house_lights.change_lights(
        ConversationActionCall("host", SMART_HOME_LIVE.name, {"state": "off"}), lamp_ids,
        before, lambda *args: None, lambda: next(snapshots), lambda key: pytest.fail("unexpected"))
    assert receipt.output["status"] == "partial" and receipt.output["confirmed"] == 4


def test_legacy_parser_leaves_registered_scope_to_core(tmp_path, monkeypatch):
    from eva.operations.appliance_fastpath import ApplianceFastPathEngine
    engine = ApplianceFastPathEngine(runtime_root=tmp_path, ha_config_loader=lambda: {})
    monkeypatch.setattr(engine, "_ha_connection_params", lambda: ("fake", "fake", True))
    monkeypatch.setattr(engine, "_ha_request", lambda *args: pytest.fail("unexpected dispatch"))
    for text in (SPOKEN, "Doe de lampen in huis uit.", "Doe het licht in huis uit.", "Zet alle lampen thuis uit.",
                 "Doe alle lampen in de keuken uit.", "Kun je de lampen in de keuken aanzetten?",
                 "Zet de lichten bij huis aan.", "Doe alle lampen in huis uit.", "Wil je alle lampen uit doen want we gaan slapen?"):
        assert engine._try_fast_home_assistant_turn(text, text.lower(), owner_name="test") is None


@pytest.mark.parametrize("text", [
    "Welterusten Eva, ik ga slapen. Wil je alle lichten uit doen?",
    "Wij gaan nu naar bed. Kun je alle lampen uitzetten?",
    "Slaap lekker. Doe alle lampen uit.", "Welterusten Eva, doe alle lampen uit.", "Slaap lekker zet alle lampen uit",
    "Ik ga naar bed. Schakel alle verlichting uit.",
])
def test_explicit_lights_after_bedtime_opening(monkeypatch, text):
    flow, _, posts, reads, model = scenario(monkeypatch)
    result = flow.respond(turn(text=text, principal="tester"))
    assert not model.calls and len(posts) == 1 and len(reads) == 2
    assert result.text == "Alle lampen zijn uit. Slaap lekker."


@pytest.mark.parametrize("text", [
    "Ik ga naar bed en schakel alle verlichting uit.",
    "Ik ga slapen", "Welterusten", "Welterusten, alle lampen uit?",
    "Als ik zeg welterusten, wil je alle lichten uit doen?",
    "Je zei welterusten, ik ga slapen. Zet alle lampen uit.",
    "Ik ga nu niet slapen. Zet alle lampen uit.", "Ik ga slapen. Zet de lampen niet uit.",
    "Ik ga naar bed. Wil je alle lampen uitdoen behalve in de keuken?",
    "Ik ga slapen. Wil je alle lampen uitdoen? Toch niet.",
])
def test_bedtime_is_not_a_command(monkeypatch, text):
    assert house_lights.light_request(text) is None


def test_light_command_preserves_accents_active_turn_and_binding():
    from types import SimpleNamespace

    text = "Hé, wil je de lampen in de logé uitzetten?\n[Eerder in dit lopende spraakgesprek: alles aan]"
    t = turn(text=text, principal="tester")
    assert house_lights.light_request(text) == house_lights.LightRequest("off", False, "logé")
    call = house_lights.light_call(t, SMART_HOME_LIVE.name)
    assert call is not None
    assert call.arguments == {"state": "off", "target": "logé", "operation": "control_lights"}
    assert call.call_id == "eva_lights_" + sha256((t.message_id + "\n" + text).encode()).hexdigest()[:32]
    base = dict(audience=t.audience, conversation_id=t.conversation_id, text=text, message_id=t.message_id)
    for field in ("media_context", "reply_context", "observation_binding", "project_id"):
        scoped = SimpleNamespace(**base, **{field: "bound"})
        assert house_lights.light_call(scoped, SMART_HOME_LIVE.name) is None
    guest = SimpleNamespace(**{**base, "conversation_id": "household:guest:example"})
    assert house_lights.light_call(guest, SMART_HOME_LIVE.name) is None


def test_duplicate_ordinary_light_aborts_before_dispatch_and_excluded_groups_do_not_count():
    call = ConversationActionCall("host", SMART_HOME_LIVE.name, {"state": "off"})
    lamps = [_light("a", "off"), _light("b", "unavailable"), _light("c", "on", friendly_name="LED Ring"),
             _light("group", "on", entity_id=["light.a"])]
    registered = {"light.a", "light.b", "light.c", "light.group", "light.absent"}

    def never(*args):
        pytest.fail("unexpected write or readback")

    result = house_lights.change_lights(call, registered, lamps, never, never, never)
    assert result.output["status"] == "partial"
    assert result.output["confirmed"] == 1 and result.output["unavailable"] == 2
    with pytest.raises(ValueError, match="Duplicate light"):
        house_lights.change_lights(call, registered, [*lamps, _light("a", "on")], never, never, never)


def test_private_rules_and_unknown_guest_cause_are_not_invented():
    from eva.application.guest_conversation import guest_reply
    instructions = guest_reply(40)
    assert "gekoppelde privégesprek" in instructions and "Visite-modus (Privéschild) staat aan" not in instructions

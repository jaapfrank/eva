"""Host callbacks only; no external Home Assistant instance is contacted."""
from urllib.error import HTTPError

import pytest

from eva.application.cancellation import WorkInterrupted
from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.providers import house_lights
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE


def _off() -> ConversationActionCall:
    return ConversationActionCall("host", SMART_HOME_LIVE.name, {
        "operation": "control_lights", "target": "alle lampen", "state": "off",
    })


def _unexpected(*args: object) -> None:
    pytest.fail("unexpected write or verification")


@pytest.mark.parametrize("text, room", [
    ("Dank je wel, kun je de lampen op zolder uitzetten?", "zolder"),
    ("Hé Eva, doe het licht in de keuken uit.", "keuken"),
    ("Wil je de lampen in het hele huis uitschakelen?", ""),
    ("Alle lichten overal uit", ""),
])
def test_one_light_grammar_for_text_and_voice(text: str, room: str) -> None:
    expected = house_lights.LightRequest("off", False, room)
    assert house_lights.light_request(text) == expected
    spoken = "[Stemherkenning: geverifieerde spreker is Tester (86% stemmatch)] " + text
    assert house_lights.light_request(spoken + "\n[Eerder in dit lopende spraakgesprek: aan]") == expected


@pytest.mark.parametrize("text", [
    "Zet de lampen in de keuken uit behalve de eettafel",
    "Schakel alle lampen in de keuken en gang uit",
    "Zet alle lampen uit en vertel of het gelukt is",
    "Ik ga naar bed en doe alle lampen uit.",
    "Vertel Eva dat ze alle lampen uit moet doen.",
    "Doe de lampen in de keuken uit?",
    "Wil je de lampen in de keuken niet uitzetten?",
])
def test_incomplete_or_compound_request_does_not_authorize_partial_action(text: str) -> None:
    assert house_lights.light_request(text) is None


def test_second_probe_confirms_only_matching_entity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(house_lights.time, "sleep", lambda delay: None)
    writes: list[list[str]] = []
    before = [{"entity_id": name, "state": "on"} for name in ("light.b", "light.a")]

    def lost(ids: list[str], state: str) -> None:
        writes.append(ids)
        raise TimeoutError

    receipt = house_lights.change_lights(
        _off(), {"light.b", "light.a", "light.c"}, before, lost,
        lambda: [{"entity_id": "light.a", "state": "off"}],
        lambda key: {"entity_id": "light.a", "state": "off"},
    )
    assert writes == [["light.a", "light.b"]]
    assert receipt.output["status"] == "partial"
    assert receipt.output["confirmed"] == 1
    assert receipt.output["unconfirmed"] == 1
    assert receipt.output["unavailable"] == 1
    assert receipt.output["external_state_verified"] is False


@pytest.mark.parametrize("failure", [WorkInterrupted, ConversationConflict])
def test_revoked_after_inventory_skips_readback(failure: type[Exception]) -> None:
    def denied(*args: object) -> None:
        raise failure("stopped")

    with pytest.raises(failure, match="stopped"):
        house_lights.change_lights(_off(), {"light.a"}, [{"entity_id": "light.a", "state": "on"}],
                                  denied, _unexpected, _unexpected)


def test_failed_owner_authority_never_claims_verified_result() -> None:
    from email.message import Message

    def denied(*args: object) -> None:
        raise HTTPError("https://unused.invalid", 403, "denied", Message(), None)

    receipt = house_lights.change_lights(
        _off(), {"light.a"}, [{"entity_id": "light.a", "state": "on"}], denied, _unexpected, _unexpected)
    assert receipt.output == {"status": "authentication_failed"}


def test_no_write_when_already_off_or_above_batch_limit() -> None:
    for size, state, status in [(1, "off", "verified"), (257, "on", "unavailable")]:
        names = {f"light.b{i}" for i in range(size)}
        rows = [{"entity_id": key, "state": state} for key in names]
        receipt = house_lights.change_lights(_off(), names, rows, _unexpected, _unexpected, _unexpected)
        assert receipt.output["status"] == status

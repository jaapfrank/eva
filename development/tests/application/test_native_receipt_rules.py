"""Optional provider and durable receipt identities survive native route selection."""
from types import SimpleNamespace

import pytest

from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
from eva.application.read_alternative import alternative_read, failed_state_target
from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256
from eva.providers import receipt_policies

API = "home_assistant_request"
INVENTORY = "read_home_assistant_inventory"


def failed_read():
    call = ConversationActionCall("first", API, {
        "transport": "rest", "method": "GET", "path": "/api/states/light.study",
        "target_query": "", "body_json": "", "response_pointer": "/state", "offset": 0, "limit": 1,
    })
    return ConversationActionReceipt(call, {"status": "verified",
        "result": {"success": False, "request_sent": True, "http_status": 504}})


def test_absent_provider_cannot_create_a_retry_and_can_be_installed_later(monkeypatch):
    item = failed_read()
    before = canonical_sha256(item.output)

    def absent(name):
        raise ModuleNotFoundError("uninstalled", name=name)

    with monkeypatch.context() as patch:
        patch.setattr(receipt_policies, "import_module", absent)
        assert failed_state_target(item) is None
        assert alternative_read([item], (INVENTORY,)) is None
        assert receipt_policies.retained_source_action_names() == ()
    selected = alternative_read([item], (INVENTORY,))
    assert selected is not None and selected.name == INVENTORY
    assert selected.call_id == "eva_alt_" + canonical_sha256(["first", INVENTORY, selected.arguments])[:32]
    assert canonical_sha256(item.output) == before


def test_nested_dependency_error_is_not_treated_as_an_optional_provider(monkeypatch):
    def broken(name):
        raise ModuleNotFoundError("missing inner dependency", name="required_dependency")

    monkeypatch.setattr(receipt_policies, "import_module", broken)
    with pytest.raises(ModuleNotFoundError, match="missing inner dependency"):
        alternative_read([failed_read()], (INVENTORY,))


def test_projection_recomputes_hashes_without_mutating_the_original():
    observation: dict[str, JsonValue] = {"text": "source"}
    proof: dict[str, JsonValue] = {"evidence": {"observation": observation}}
    output: dict[str, JsonValue] = {"status": "verified", "result": observation, "proof": proof}
    receipt = SimpleNamespace(call=SimpleNamespace(call_id="call"), output=output)
    original_hash = canonical_sha256(output)
    native = engine()
    source = native.connector_capture_source(receipt, "thread", 0, "result", {"message": "msg"})
    manifest = {"sha256": canonical_sha256(observation)}
    expected = native.connector_projection(output, "result", manifest, None)
    assert native.connector_projection(output, "result", manifest, source) == expected
    assert expected["model_projection"]["source_receipt_sha256"] == original_hash
    assert expected["proof"]["evidence"]["observation"]["observation_sha256"] == manifest["sha256"]
    assert native.connector_source_matches(source, receipt)
    assert canonical_sha256(output) == original_hash
    observation["text"] = "changed"
    assert not native.connector_source_matches(source, receipt)
    assert native.connector_projection(output, "result", manifest, None) != expected

"""Public and private boundaries enforced by the dashboard engine."""

import pytest

from eva.application.task_runtime import engine


def test_stream_negotiation_ignores_disabled_and_invalid_choices():
    accepts = engine().dashboard_ndjson
    assert not accepts("application/x-ndjson;q=0, application/x-ndjson;q=bad")
    assert accepts("application/json, APPLICATION/X-NDJSON; charset=utf-8; Q=0.9")


def test_household_commands_bind_position_and_private_access():
    command = engine().dashboard_mutation
    body = dict(provision_id="id", expected_revision=1, binding_sha256="b" * 64, request_id="r")
    for action, private in (("adopt", True), ("pause", False), ("stop", False)):
        assert command("command", dict(body, action=action), False) == (
            "dashboard_household_provision_command", ["id", action, 1, "b" * 64, "r"], private
        )
    for change in ({"expected_revision": True}, {"binding_sha256": "B" * 64}, {"owner": "override"}):
        with pytest.raises(ValueError):
            command("command", dict(body, action="stop", **change), False)
    with pytest.raises(ValueError):
        command("command", dict(body, action="pause"), True)


def test_reviews_mask_unknown_reasons_without_altering_private_record():
    record = {"blocker": "private context", "reason": "secret", "internal_notes": "secret"}
    page = {"latest_review": record, "review_lanes": {"private": {"unresolved_review": record}}}
    result = engine().dashboard_reviews(page, None)
    masked = {"reason": None, "blocker": "unavailable"}
    assert result["latest_review"] == masked
    assert result["review_lanes"]["private"]["unresolved_review"] == masked
    assert record["reason"] == "secret"


def test_memory_confirmation_and_canonical_source_id_are_strict():
    change = engine().dashboard_memory_change
    assert change("forget", {"confirm": True}, True)
    assert not change("forget", {"confirm": 1}, True)
    assert not change("correct", {"text": " "}, True)
    assert not change("correct", {"text": "x", "owner": "override"}, False)
    valid = engine().dashboard_source_id
    source = "e80e0102-28a8-4590-a6ac-5e745452f202"
    assert valid(source)
    assert not valid(source.upper())
    assert not valid(source.replace("-", ""))

"""Private source selection and revision hints use only synthetic data."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from eva.application.task_runtime import engine
from eva.contracts.canonical_json import JsonValue, canonical_json_bytes, canonical_sha256
from tests.postgres.test_memory_rules import DOC, HASH, NOW


def test_private_channel_identity_is_bound_to_the_actual_ingress():
    runtime = engine()
    store = SimpleNamespace(_owner="owner", _binding="binding", _tenant="test", _installation="installation")
    turn = SimpleNamespace(tenant_id="test", installation_id="installation", project_id=None,
        principal_id="owner", conversation_id="voice:private", audience=DOC.audience)
    assert runtime.retention_private_channels(store, turn, None) == ("dashboard:binding",)
    assert runtime.retention_private_channels(store, turn, "telegram:1") == ("dashboard:binding", "telegram:1")
    turn.conversation_id = "telegram:2"
    assert runtime.retention_private_channels(store, turn, "telegram:1") == ()
    turn.conversation_id = "telegram:1"
    turn.principal_id = "telegram:1"
    assert runtime.retention_private_channels(store, turn, "telegram:1") == ()
    turn.audience = SimpleNamespace(kind="private_person", principal_id=turn.principal_id)
    assert runtime.retention_private_channels(store, turn, "telegram:1") == ("dashboard:binding", "telegram:1")
    turn.project_id = "confined"
    assert runtime.retention_private_channels(store, turn, "telegram:1") == ()


def test_ingress_excerpt_keeps_full_verified_text_for_learning_but_limits_presentation():
    runtime = engine()
    text = "🌳é" * 2500
    original = {"kind": "conversation_ingress", "principal_id": DOC.principal_id,
                "conversation_id": DOC.conversation_id, "message_id": DOC.source_ref, "text": text}
    args = (None, None, NOW, NOW, False, False, True)
    source, initial = runtime.retention_source_excerpt(DOC, original, *args)
    assert source["truncated"] and len(source["text"]) == 4096
    assert source["text"].startswith(text[:4000]) and source["text"].endswith("opgenomen.]")
    assert initial[3] == text and initial[2] == DOC.occurred_at
    import hashlib
    assert initial[1] == hashlib.sha256(text.encode()).hexdigest()
    for changes in ({"message_id": "other"}, {"content_erasure": {}}, {"project_id": "other"}, {"text": " "}):
        with pytest.raises(RuntimeError, match="ingress scope differs"):
            runtime.retention_source_excerpt(DOC, dict(original, **changes), *args)
    with pytest.raises(RuntimeError, match="ingress scope differs"):
        runtime.retention_source_excerpt(DOC, original, None, None, NOW + timedelta(seconds=1), NOW,
                                         False, False, True)


def test_reference_hint_includes_both_revisions_and_their_ordinary_sources_or_declines():
    runtime = engine()
    edges = {("owner", "first", "parent-proof"): (("second", "child-proof"),)}
    assert set(runtime.retention_reference_keys(edges)) == {
        ("owner", "first", "parent-proof"), ("owner", "first", "conversation-reply:first"),
        ("owner", "second", "child-proof"), ("owner", "second", "conversation-reply:second"),
    }
    assert not runtime.retention_reference_keys({("owner", str(i), "proof"): () for i in range(129)})


def test_draft_source_and_context_are_stable_bounded_and_do_not_mutate_history():
    runtime = engine()
    first = {"state": "verified", "completed_at": NOW.isoformat(), "spec_sha256": HASH,
             "result_available": True, "stop_requested": False, "recent_outcome": True}
    signal = ((NOW + timedelta(seconds=1)).isoformat(), "b" * 64, {"note": "🌳" * 300})
    jobs = [first, dict(first, spec_sha256="c" * 64),
            dict(first, result_available=1, completed_at=signal[0])]
    assert runtime.sensor_draft_source(jobs, HASH, None)["completed_spec_sha256"] == HASH
    assert runtime.sensor_draft_source(jobs, HASH, signal) == {
        "mandate_sha256": HASH, "family_sha256": signal[1], "changed_at": signal[0],
    }
    context = {"available": True, "sources": ["first", "é" * 1800]}
    view = runtime.sensor_draft_context(context, signal, signal[1])
    assert view["truncated"] and view["sources"] == ["first"]
    assert len(canonical_json_bytes(view)) <= 4096
    assert len(context["sources"]) == 2 and "current_preparation" not in context
    assert runtime.sensor_draft_context(context, signal, HASH) is context


def test_feedback_rechecks_payload_and_adoption_before_using_the_owner_response():
    runtime = engine()
    payload: dict[str, JsonValue] = {"data": {"intent_id": "intent", "owner_principal_id": "owner", "feedback": "test"}}
    adoption: dict[str, JsonValue] = {"data": {"intent_id": "intent"}}
    row = SimpleNamespace(payload=payload, adoption=adoption, payload_sha256=bytes.fromhex(canonical_sha256(payload)),
                          adoption_sha=bytes.fromhex(canonical_sha256(adoption)))
    ref = runtime.sensor_feedback(row, "owner", None)
    assert ref == {"intent_id": "intent", "feedback_sha256": canonical_sha256(payload)}
    assert runtime.sensor_feedback(row, "owner", ref)["owner_feedback"] == "test"
    with pytest.raises(ValueError, match="source differs"):
        runtime.sensor_feedback(row, "other", ref)
    row.adoption["data"]["intent_id"] = "other"
    with pytest.raises(ValueError, match="source differs"):
        runtime.sensor_feedback(row, "owner", None)

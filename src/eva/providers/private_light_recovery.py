"""One private light dispatch per turn step. A reservation proves no physical effect."""

from datetime import UTC, datetime
from typing import Any

from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, external_timeline_scope
from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationConflict
from eva.contracts.canonical_json import canonical_sha256


def _journal(provider, turn, step):
    if type(step) is not int or step < 0:
        raise ConversationConflict("Invalid light action step")
    scope = external_timeline_scope(turn.tenant_id, turn.installation_id, "Light control requires a scope")
    key = canonical_sha256([turn.principal_id, turn.conversation_id, turn.message_id])
    return PostgresOperationalTimeline(provider._effect_engine, scope), "light-dispatch:" + key


def _binding(provider, turn):
    if not provider._is_authorized(turn, write_effect=True):
        raise ConversationConflict("Light permission is no longer available")
    ha = provider._ha
    return canonical_sha256([turn.text, turn.occurred_at, ha.endpoint_url, ha.credential,
                             ha.api_enabled, sorted(ha.effect_allowlist)])


def reserve(provider, turn, step, targets, desired, *, simple):
    if provider._effect_engine is None or turn.audience.kind != "private_person":
        return
    check_cancellation()
    timeline, thread = _journal(provider, turn, step)
    binding = _binding(provider, turn)
    # Derive a toggle from the original observation only. Do not retain room
    # names, device IDs, the request, or the inventory in this marker.
    expected = []
    if simple:
        for entity, current in targets.items():
            state = desired if desired in ("on", "off") else {"on": "off", "off": "on"}[current]
            expected.append(canonical_sha256([thread, entity, state]))
    events = timeline.events(thread)
    if events:
        previous = events[-1].payload["data"]
        last = previous.get("step") if isinstance(previous, dict) else None
        if (not isinstance(previous, dict) or previous.get("binding") != binding
                or type(last) is not int or last >= step):
            raise ConversationConflict("Light command already reserved or changed")
    try:
        # Keep all steps on the same thread. An earlier read can be ephemeral,
        # so recovery cannot depend on finding a receipt for step zero.
        fields: dict[str, Any] = dict(thread_id=thread, checkpoint_id=f"{thread}:reserved:{step}",
            event_type="LIGHT_DISPATCH_RESERVED", phase="light_dispatch_reserved", status="completed",
            occurred_at=datetime.now(UTC).replace(microsecond=0),
            data={"binding": binding, "step": step, "expected": expected})
        if events:
            timeline.transition(expected_revision=len(events), **fields)
        else:
            timeline.create_thread(**fields)
    except Exception as exc:
        # A concurrent winner or an unknown commit outcome must both stop dispatch.
        raise ConversationConflict("Cannot reserve a unique light command") from exc
    if binding != _binding(provider, turn):
        raise ConversationConflict("Light authority changed before dispatch")
    check_cancellation()


def recover(provider, turn, step, name):
    if provider._effect_engine is None or turn.audience.kind != "private_person":
        return None
    timeline, thread = _journal(provider, turn, step)
    events = timeline.events(thread)
    if not events:
        return None
    check_cancellation()
    binding = _binding(provider, turn)
    expected = []
    simple = True
    for event in events:
        data = event.payload["data"]
        targets = data.get("expected") if isinstance(data, dict) else None
        if (event.event_type != "LIGHT_DISPATCH_RESERVED" or not isinstance(data, dict)
                or data.get("binding") != binding or not isinstance(targets, list)):
            raise ConversationConflict("Cannot confirm this light command with the current binding")
        simple = simple and bool(targets)
        expected.extend(targets)
    confirmed = False
    if simple and expected:
        try:
            rows = provider._fetch_states()
            observed = {canonical_sha256([thread, row["entity_id"], row.get("state")]) for row in rows
                        if row.get("state") in ("on", "off")}
            confirmed = (len({row["entity_id"] for row in rows}) == len(rows)
                         and all(item in observed for item in expected))
        except (ConversationConflict, WorkInterrupted):
            raise
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            pass
    check_cancellation()
    if binding != _binding(provider, turn):
        raise ConversationConflict("Light authority changed during readback")
    # Terminal for this turn. Do not feed a reconstructed target to another tool.
    call = ConversationActionCall("eva_recheck_" + thread[-32:], name, {"operation": "control_lights"})
    return ConversationActionReceipt(call, {"status": "effect_recovered",
        "operation": "control_lights", "external_state_verified": confirmed,
        "guidance": "Geen nieuwe schakelopdracht geven. Alleen de huidige stand is gecontroleerd."})

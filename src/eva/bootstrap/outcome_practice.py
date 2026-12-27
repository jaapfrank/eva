"""Turn scoped tool checkpoints into anonymous, reproducible AIDE² observations."""
from datetime import UTC, datetime, timedelta
from itertools import groupby
import re
from types import SimpleNamespace

import sqlalchemy as sa

from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import (
    _event_from_row, _state_from_event, operational_checkpoints, operational_events,
)
from eva.application.outcome_learning import negative_fields
from eva.application.practice_skill import attempt_key, is_read_evidence, subject
from eva.bootstrap.dashboard_learning import _data
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.aide2_decisions import scope_key


# With second-resolution checkpoints two ticks give a lower bound of
# one second actually spent waiting for proof after the dispatch.
_DELAY = timedelta(seconds=2)
_CATALOG = {"discover_tools", "discover_connector_tools", "list_reusable_procedures"}


def reply_time(recorded: datetime, completed: object) -> datetime:
    """The host records completion alongside the original exchange timestamp."""
    if isinstance(completed, str) and len(completed) <= 40:
        try:
            actual = datetime.fromisoformat(completed)
            if actual.tzinfo == UTC and actual >= recorded:
                return actual
        except ValueError:
            pass
    return recorded


def _mcp_read(admitted, prepared, output, dispatch, evidence) -> bool:
    config = prepared.get("tool_configuration_sha256")
    return (isinstance(config, str) and re.fullmatch("[0-9a-f]{64}", config) is not None
            and prepared.get("expected_proof") == {}
            and isinstance(prepared.get("observation_tool_name"), str) and bool(prepared["observation_tool_name"])
            and canonical_sha256(prepared.get("observation_arguments")) == canonical_sha256(prepared["arguments"])
            and output.get("transport") == "mcp_gateway"
            and output.get("operation_kind", "read") == "read"
            and output.get("external_state_verified") is not False
            and output.get("tool_configuration_sha256") == config
            and evidence.get("source") == "mcp_gateway_read" and is_read_evidence(evidence)
            and all(canonical_sha256(prepared.get(k)) == canonical_sha256(admitted.get("request_" + k))
                    for k in ("tool_configuration_sha256", "observation_tool_name", "observation_arguments"))
            and (not dispatch or (dispatch.get("provider_ref") == config
                 and dispatch.get("details") == {"operation_kind": "read", "provider_call_deferred": True})))


def _recovered_group(name: str, expected: dict, evidence: dict) -> bool:
    """A later aggregate state alone cannot confirm the same group members."""
    marker = evidence.get("practice_readback")
    if name != "set_home_assistant_light" or not isinstance(marker, dict):
        return False
    first, observed = marker.get("previous"), marker.get("observed")
    if not isinstance(first, dict) or not isinstance(observed, dict):
        return False
    states, current = first.get("member_states"), evidence.get("member_states")
    wanted = expected.get("state")
    return (wanted in ("on", "off") and isinstance(expected.get("entity_id"), str)
            and expected["entity_id"].startswith("light.")
            and first.get("source") == evidence.get("source") == "home_assistant"
            and observed.get("entity_id") == first.get("entity_id") == evidence.get("entity_id") == expected["entity_id"]
            and first.get("group_verification") == "partial" and evidence.get("group_verification") == "complete"
            and evidence.get("group_state_confirmed") is True and evidence.get("unverified_member_ids") == []
            and isinstance(states, dict) and 1 <= len(states) <= 32 and observed.get("member_states") == states
            and any(v in ("unknown", "unavailable") for v in states.values())
            and current == dict.fromkeys(states, wanted))


def _steps(conn, owner, now, log):
    """Only direct retained private ingress from the same authorized exchange window."""
    a = operational_events.alias("practice_admission")
    admission = a.c.payload["data"]
    private = log.actor.table
    eligible = sa.select(a.c.thread_id, log.thread_id.label("source"), log.actor, log.channel, log.reply_at, log.finished,
                         log.occurred_at.label("started")).select_from(a.join(private, sa.and_(
        log.question | log.archived_step, log.actor == admission["principal_id"].astext,
        log.thread_id == sa.literal("conversation:") + admission["source_message_id"].astext,
        log.channel == admission["conversation_id"].astext, log.occurred_at == a.c.occurred_at
    ))).where(a.c.tenant_id == owner._scope.tenant_id, a.c.installation_id == owner._scope.installation_id,
              a.c.event_type == "TOOL_REQUEST_ADMITTED", a.c.sequence == 1,
              a.c.occurred_at.between(now - timedelta(days=14), now),
              admission["execution_namespace"].astext.is_(None)
    ).order_by(a.c.occurred_at.desc(), a.c.thread_id).limit(192).subquery()
    e, c = operational_events.c, operational_checkpoints.c
    events = operational_events.join(eligible, e.thread_id == eligible.c.thread_id).join(
        operational_checkpoints, sa.and_(e.tenant_id == c.tenant_id, e.installation_id == c.installation_id,
                                       e.thread_id == c.thread_id, e.operation_id == c.operation_id))
    query = sa.select(operational_events, eligible.c.source, eligible.c.actor, eligible.c.channel,
                      eligible.c.started, eligible.c.reply_at, eligible.c.finished, c.revision, c.status.label("current_status"),
                      c.phase.label("current_phase"), c.checkpoint_id.label("current_id")).select_from(events).where(
        e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id,
        c.revision.in_((3, 4)), c.status.in_(("completed", "failed")),
        e.occurred_at.between(eligible.c.started, now), sa.func.pg_column_size(e.payload) < 131072,
        sa.not_(e.payload["data"].has_key("content_erasure")),
        sa.not_(e.payload["data"].has_key("content_compaction"))
    ).order_by(e.thread_id, e.sequence)
    for _, group in groupby(conn.execute(query.execution_options(yield_per=16)), key=lambda row: row.thread_id):
        rows = list(group)
        first, end = rows[0], rows[-1]
        if (len(rows) != end.revision or end.current_id != end.checkpoint_id
                or [r.event_type for r in rows[:-1]] != ["TOOL_REQUEST_ADMITTED", "TOOL_PREPARED"]
                + (["TOOL_EXECUTED"] if len(rows) == 4 else [])
                or any(r.occurred_at > s.occurred_at for r, s in zip(rows, rows[1:]))):
            continue
        states = [_state_from_event(_event_from_row(row)) for row in rows]
        if (any(state.updated_at != row.occurred_at or row.sequence != i
                for i, (row, state) in enumerate(zip(rows, states), 1))
                or states[-1].phase != end.current_phase or states[-1].status != end.current_status
                or states[0].phase != "admitted" or states[1].phase != "tool_prepared"
                or (len(rows) == 4 and states[2].phase != "tool_executed")):
            continue
        data = [_data(row) for row in rows]
        admitted, prepared = data[:2]
        step = admitted.get("step_index", 0)
        name = admitted.get("action_name")
        turn = SimpleNamespace(tenant_id=owner._tenant_id, installation_id=owner._installation_id,
            message_id=admitted["source_message_id"], principal_id=first.actor, conversation_id=first.channel)
        if (type(step) is not int or step < 0 or not isinstance(name, str) or not name
                or first.thread_id != "tool:" + PostgresExternalConversationTools._historical_operation_id(
                    turn, name, admitted, step)
                or first.thread_id != "tool:" + first.operation_id
                or not isinstance(admitted.get("action_arguments"), dict)
                or not isinstance(admitted.get("action_call_id"), str) or not admitted["action_call_id"]
                or not isinstance(prepared.get("arguments"), dict)
                or not isinstance(prepared.get("tool_name"), str)
                or not isinstance(prepared.get("expected_proof"), dict)
                or any(canonical_sha256(prepared[k]) != canonical_sha256(admitted.get("request_" + k))
                       for k in ("tool_name", "arguments", "expected_proof"))):
            continue
        dispatch = data[2].get("dispatch") if len(rows) == 4 else {}
        if not isinstance(dispatch, dict) or (len(rows) == 4 and dispatch.get("accepted") is not True):
            continue
        proof = data[-1].get("proof", {})
        output = admitted.get("receipt_output")
        if not isinstance(proof, dict) or not isinstance(output, dict):
            continue
        evidence = proof.get("evidence", {})
        expected = prepared["expected_proof"]
        verified = end.event_type == "STATE_VERIFIED"
        if not isinstance(evidence, dict) or (verified and (
                states[-1].phase != "state_verified" or states[-1].status != "completed" or "evidence" not in proof
                or ((not expected or evidence.get("source") == "mcp_gateway_read")
                    and not _mcp_read(admitted, prepared, output, dispatch, evidence))
                or any(canonical_sha256(proof.get(k)) != canonical_sha256(expected)
                                       for k in ("expected", "observed")))):
            continue
        observed = evidence.get("observation")
        negative = any(negative_fields(value) for value in (expected, evidence, observed,
            dispatch.get("details"), output, output.get("result"), output.get("operation_result")))
        # The normal path commits TOOL_EXECUTED before observing. Only a
        # resumed prepared checkpoint can be verified without a new dispatch.
        signals = []
        if end.event_type == "STATE_VERIFICATION_CONFLICT" and end.current_phase == "verification_conflict":
            signals.append("conflict")
        if (end.event_type == "STATE_VERIFICATION_TIMED_OUT" and end.current_phase == "verification_timed_out") or (
                verified and len(rows) == 4 and end.occurred_at - rows[2].occurred_at >= _DELAY):
            signals.append("delayed_proof")
        if verified and len(rows) == 3:
            signals.append("resumed")
        catalog = None
        if verified and not negative and len(rows) == 4 and name in _CATALOG and observed:
            catalog = canonical_sha256([name, admitted["action_arguments"], prepared,
                admitted.get("request_tool_configuration_sha256"), observed])
        final = reply_time(first.reply_at, first.finished) if first.reply_at else None
        task = "reply_committed" if final and end.occurred_at <= final <= now else "unknown"
        key = canonical_sha256([bytes(r.payload_sha256).hex() for r in rows])
        resource = subject(SimpleNamespace(name=name, arguments=admitted["action_arguments"]))
        read = verified and output.get("external_state_verified") is not False and is_read_evidence(evidence)
        scope = scope_key(owner._tenant_id, owner._installation_id, first.actor)
        origin = attempt_key(scope, first.channel, turn.message_id, admitted["action_call_id"])
        recovered = verified and not negative and _recovered_group(name, expected, evidence)
        if recovered:
            signals.append("conflict")
        if recovered or ("conflict" in signals and evidence.get("practice_readback") == {"unresolved": True}):
            origin = attempt_key(scope, first.channel, turn.message_id, first.operation_id)
        yield first.source, step, first.actor, first.started, end.occurred_at, signals, catalog, (
            "step_verified" if verified and not negative else "step_failed"), task, key, resource, read, origin


def samples(conn, owner, now, log, corrections):
    result, steps = [], {}
    resources, reads, pending = {}, {}, {}
    discovered: set[str] = set()

    def add(actor, key, signal, outcome, task, count, started, ended, **extra):
        if ended < started:
            return
        result.append((ended, key, dict(
            scope_sha256=scope_key(owner._tenant_id, owner._installation_id, actor),
            event_sha256=key, signal=signal, outcome=outcome, task_outcome=task, steps=count,
            elapsed_ms=(ended - started) // timedelta(milliseconds=1), **extra)))

    for row in sorted(_steps(conn, owner, now, log), key=lambda r: (r[0], r[1])):
        source, index, actor, start, end, signals, catalog, outcome, task, key, resource, read, origin = row
        count, previous, prior_time = steps.get(source, (0, None, start))
        if index != count or end < prior_time:
            continue
        steps[source] = (count + 1, catalog, end)
        if read:
            for prior, target in pending.get(source, ()):
                if (resource and resource == target) or prior["signal"] == "tool_detour":
                    prior["recheck"] = (prior["recheck"][0], "verified" if outcome == "step_verified" else "failed")
        pending[source] = []
        # A verified catalog lookup before the first read is not an edit.
        # Never skip a gap, a failed lookup or a different resource.
        first_read = index == 0 or source in discovered
        if first_read and catalog and not resource:
            discovered.add(source)
        else:
            discovered.discard(source)
        if resource:
            resources.setdefault(source, set()).add(resource)
            if read and first_read:
                reads[source] = (resource, "verified" if outcome == "step_verified" else "failed")
        if catalog and catalog == previous:
            signals.append("tool_detour")
        for signal in signals:
            recovered = signal == "conflict" and outcome == "step_verified"
            add(actor, key, signal, outcome, task, count + 1, start, end,
                recheck=(origin, "verified" if recovered else "unresolved"))
            if recovered:
                continue
            pending[source].append((result[-1][2], resource))
    for flag in corrections:
        if flag.signal in {"dispute", "misunderstanding", "rephrase"}:
            count, _, last = steps.get(flag.asked, (0, None, flag.asked_at))
            finished = reply_time(flag.answered_at, flag.finished)
            if last <= finished:
                check = reads.get(flag.thread_id)
                result_code = check[1] if check and resources.get(flag.asked) == {check[0]} else "unresolved"
                prior = canonical_sha256({"conversation_id": flag.channel,
                                          "message_id": flag.asked.removeprefix("conversation:")})
                scope = scope_key(owner._tenant_id, owner._installation_id, flag.actor)
                key = attempt_key(scope, flag.channel, flag.thread_id.removeprefix("conversation:"), prior)
                add(flag.actor, bytes(flag.payload_sha256).hex(), "correction", "corrected", "reply_committed",
                    count, flag.asked_at, finished, recheck=(key, result_code))
    return [row for _, _, row in sorted(result, key=lambda x: (x[0], x[1]))[-64:]]

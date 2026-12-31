"""Read the current owner's private journal. Never persist this projection."""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import groupby
import re
from types import SimpleNamespace
from typing import NotRequired, TypedDict
import unicodedata

import sqlalchemy as sa

from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import operational_events
from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
from eva.adapters.postgres.people_memory_overview import PostgresOwnerMemorySources
from eva.adapters.postgres.preference_sources import _read
from eva.application.task_runtime import engine as memory_engine
from eva.application.outcome_learning import CATALOG
from eva.application.preference_feedback import PreferenceExchange
from eva.bootstrap.contact_catalog import _ALWAYS_VISIBLE_APPLIANCE_TOOLS, _DEFERRED_SECONDARY_HA_AND_PROC_TOOLS
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.hermes_working_memory import _contains_raw_secret


class Step(TypedDict):
    at: str
    kind: str
    status: str
    index: int
    action: str
    elapsed_ms: NotRequired[int]


class Trace(TypedDict):
    id: str
    at: str
    channel: str
    status: str
    question: str
    answer: str
    steps: list[Step]
    next_step: str


_Key = tuple[str, str, str]
_TOOL = {"TOOL_PREPARED": "prepared", "TOOL_EXECUTED": "dispatched", "STATE_VERIFIED": "proof_recorded",
         "STATE_VERIFICATION_CONFLICT": "conflict", "STATE_VERIFICATION_TIMED_OUT": "timed_out",
         "TOOL_REJECTED": "rejected", "RECOVERY_FAILED": "failed", "RECOVERY_NEEDS_HELP": "needs_help"}
_FAILED = {"conflict", "timed_out", "rejected", "failed", "needs_help"}
_ACTIONS = CATALOG | _ALWAYS_VISIBLE_APPLIANCE_TOOLS | frozenset(_DEFERRED_SECONDARY_HA_AND_PROC_TOOLS)
_ACTIONS |= {"control_or_read_smart_home", "search_public_info"}
_ACTION_BY_HASH = {sha256(name.encode()).hexdigest(): name for name in _ACTIONS}
_SECRET = re.compile(
    r"wachtwoord|paswoord|password|passphrase|geheim|secret|kluis|api[\s_-]*(?:key|sleutel)|access[\s_-]*key|"
    r"token|authorization|bearer|cookie|private[\s_-]*key|inlog|(?:pin|toegangs|verificatie|bevestigings)code|"
    r"\b(?:otp|pin|2fa|mfa|code|totp|ssh|www)\b|://|[@<>{}=\\]|[\w-]{25,}|\d(?:[\s.-]*\d){3,}|"
    r"\b(?:ghp_|github_pat_|sk-|am_us_|inv_|eyJ|xox[bpa]-)|^\s*/", re.I | re.M)


def _display(text: str, reply: str) -> tuple[str, str]:
    # Check the whole exchange before shortening either side. An answer may echo a credential.
    for value in (text, reply):
        normal = unicodedata.normalize("NFKC", value)
        if (_contains_raw_secret(normal) or _SECRET.search(normal)
                or any(unicodedata.category(c) in {"Cf", "Cs"} for c in normal)):
            return "[afgeschermd]", "[afgeschermd]" if reply else ""
    def brief(value: str) -> str:
        value = " ".join(value.split())
        return value[:499] + "…" if len(value) > 500 else value
    return brief(text), brief(reply)


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _tool_name(name: str) -> str:
    from eva.application.connector_receipts import CONNECTOR_ACTION_NAME
    return name if (name in _ACTIONS or name == CONNECTOR_ACTION_NAME) and re.fullmatch("[a-z][a-z0-9_]{0,63}", name) else ""


def _markers(conn: sa.Connection, owner: PostgresOwnerInitiatives, now: datetime,
             turns: dict[_Key, PreferenceExchange], fractions: dict[_Key, dict[str, int]]) -> dict[_Key, list[Step]]:
    """Query only host fields. Dispatch admission is distinct from an executed step."""
    e = operational_events.c
    d = e.payload["data"]
    scoped = sa.and_(e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id,
                     e.occurred_at.between(min(t.at for t in turns.values()), now),
                     sa.not_(d.has_key("content_erasure")), sa.not_(d.has_key("content_compaction")))
    identity = (d["principal_id"].astext, d["conversation_id"].astext,
                sa.case((e.event_type == "TOOL_REQUEST_ADMITTED", d["source_message_id"].astext),
                        else_=d["message_id"].astext))
    markers: dict[_Key, list[Step]] = defaultdict(list)
    tools: dict[str, tuple[_Key, int, str]] = {}
    models: dict[str, tuple[_Key, int, datetime]] = {}
    counts: dict[_Key, int] = defaultdict(int)
    dispatches: list[tuple[_Key, datetime, str]] = []

    def add(key: _Key, at: datetime, kind: str, status: str, index: int = 0, action: str = "") -> None:
        markers[key].append(Step(at=_stamp(at), kind=kind, status=status, index=index, action=action))

    events = conn.execute(sa.select(*identity, e.thread_id, e.event_type, e.occurred_at, e.sequence,
        e.operation_id, d["request_id"].astext.label("request_id"), d["outcome"].astext, d["action_name"].astext,
        d["step_index"], d["operation_id"].astext).where(
            scoped, sa.tuple_(*identity).in_(tuple(turns)), d["execution_namespace"].astext.is_(None),
            e.event_type.in_(("TOOL_REQUEST_ADMITTED", "CONVERSATION_MODEL_ADMITTED",
                "CONVERSATION_MODEL_RECORDED", "CONVERSATION_DISPATCH_ADMITTED", "CONVERSATION_STOP_REQUESTED"))
        ).order_by(e.occurred_at, e.thread_id, e.sequence).limit(7681))
    def timestamp(row: sa.Row) -> datetime:
        at = row.occurred_at
        if row.event_type in ("CONVERSATION_MODEL_ADMITTED", "CONVERSATION_MODEL_RECORDED"):
            us = fractions.get((row[0], row[1], row[2]), {}).get(f"{row.request_id}:{row.sequence}")
            if type(us) is int and 0 <= us < 1_000_000 and at.replace(microsecond=us) <= now:
                return at.replace(microsecond=us)
        return at

    for n, row in enumerate(sorted(events, key=timestamp) if fractions else events):
        if n == 7680:
            raise ValueError("private trace exceeds event window")
        actor, channel, message, thread, event, _, seq, op, request, outcome, name, index, dispatched = row
        at = timestamp(row)
        key = (actor, channel, message)
        if at < turns[key].at:
            continue
        control = dict(principal_id=actor, conversation_id=channel, message_id=message)
        if event == "TOOL_REQUEST_ADMITTED" and seq == 1 and isinstance(name, str):
            index = 0 if index is None else index
            if type(index) is not int or not 0 <= index < 256:
                continue
            turn = SimpleNamespace(tenant_id=owner._tenant_id, installation_id=owner._installation_id, **control)
            if thread == "tool:" + str(op) and op == PostgresExternalConversationTools._historical_operation_id(
                    turn, name, {}, index):
                tools[op] = (key, index + 1, _tool_name(name))
                add(key, at, "tool", "admitted", index + 1, _tool_name(name))
        elif event == "CONVERSATION_DISPATCH_ADMITTED" and seq == 1 and isinstance(dispatched, str):
            if thread == "conversation-dispatch:" + canonical_sha256(dict(control, operation_id=dispatched)):
                dispatches.append((key, at, dispatched))
        elif event == "CONVERSATION_STOP_REQUESTED" and seq == 1:
            if thread == "conversation-stop:" + canonical_sha256(control):
                add(key, at, "stop", "requested")
        elif isinstance(request, str) and thread == "conversation-model:" + request:
            if event == "CONVERSATION_MODEL_ADMITTED" and seq == 1:
                counts[key] += 1
                models[request] = (key, counts[key], at)
                add(key, at, "model", "admitted", counts[key])
            elif (event == "CONVERSATION_MODEL_RECORDED" and seq == 2 and request in models
                  and models[request][0] == key and outcome in (None, "succeeded", "failed")):
                _, index, began = models[request]
                add(key, at, "model", "failed" if outcome == "failed" else "recorded", index)
                parts = fractions.get(key, {})
                if at >= began and all(type(parts.get(f"{request}:{i}")) is int
                                       and 0 <= parts[f"{request}:{i}"] < 1_000_000 for i in (1, 2)):
                    markers[key][-1]["elapsed_ms"] = (at - began) // timedelta(milliseconds=1)
    for key, at, op in dispatches:
        if op in tools and tools[op][0] == key:
            add(key, at, "tool", "dispatch_admitted", *tools[op][1:])
    if tools:
        for thread, op, event, at in conn.execute(sa.select(
                e.thread_id, e.operation_id, e.event_type, e.occurred_at).where(scoped,
                e.thread_id.in_(["tool:" + op for op in tools]), e.sequence.between(2, 4),
                e.event_type.in_(tuple(_TOOL))).order_by(e.thread_id, e.sequence)):
            if op in tools and thread == "tool:" + op:
                key, number, action = tools[op]
                if at >= turns[key].at:
                    add(key, at, "tool", _TOOL[event], number, action)
    return markers


def _telegram(conn: sa.Connection, owner: PostgresOwnerInitiatives, now: datetime,
              turns: dict[_Key, PreferenceExchange], replies: dict[_Key, str],
              markers: dict[_Key, list[Step]]) -> None:
    """Bind the channel receipt to the exact committed reply, never to the most recent chat."""
    keys = [k for k, text in replies.items() if text and k[1].startswith("telegram:")]
    if not keys:
        return
    e = operational_events.c
    d = e.payload["data"]
    scoped = sa.and_(e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id,
                     e.occurred_at.between(min(turns[k].at for k in keys), now))
    threads = conn.scalars(sa.select(e.thread_id).where(scoped, e.event_type == "TELEGRAM_REPLY_PREPARED",
        sa.tuple_(d["principal_id"].astext, d["conversation_id"].astext, d["message_id"].astext).in_(keys)
    ).limit(61)).all()
    if not threads or len(threads) > 60:
        return
    rows = conn.execute(sa.select(operational_events).where(scoped, e.thread_id.in_(threads),
        e.event_type.in_(("TELEGRAM_INGRESS_ADMITTED", "TELEGRAM_REPLY_PREPARED", "TELEGRAM_DELIVERY_CLAIMED",
                          "TELEGRAM_REPLY_DELIVERED", "TELEGRAM_DELIVERY_AMBIGUOUS"))).order_by(e.thread_id, e.sequence))
    seen: set[_Key] = set()
    outcomes: dict[_Key, Step] = {}
    for thread, events in groupby(rows, key=lambda row: row.thread_id):
        history = list(events)
        if len(history) < 2 or [r.event_type for r in history[:2]] != [
                "TELEGRAM_INGRESS_ADMITTED", "TELEGRAM_REPLY_PREPARED"]:
            continue
        inbound, prepared = memory_engine().retention_event_data(history[0]), memory_engine().retention_event_data(history[1])
        if not inbound or not prepared:
            continue
        actor, sender, number = inbound.get("principal_id"), inbound.get("sender_id"), inbound.get("message_id")
        update = inbound.get("update_id")
        if (not isinstance(actor, str) or type(sender) is not int or sender <= 0 or type(number) is not int
                or number <= 0 or type(update) is not int or thread != f"telegram-inbound:{update}"
                or inbound.get("chat_id") != str(sender)):
            continue
        key = (actor, f"telegram:{sender}", f"telegram:{sender}:{number}")
        if key not in keys:
            continue
        if key in seen:
            outcomes.pop(key, None)
            continue
        seen.add(key)
        if (len(history) != 4 or history[2].event_type != "TELEGRAM_DELIVERY_CLAIMED"
                or any(r.operation_id != f"telegram-update:{update}" for r in history)
                or any(a.occurred_at > b.occurred_at for a, b in zip(history, history[1:]))
                or history[0].occurred_at != turns[key].at or history[0].sequence != 1
                or history[1].occurred_at < datetime.fromisoformat(markers[key][-1]["at"]).replace(microsecond=0)):
            continue
        claimed, result = memory_engine().retention_event_data(history[2]), memory_engine().retention_event_data(history[-1])
        digest = sha256(replies[key].encode()).hexdigest()
        if (not claimed or not result or prepared.get("principal_id") != actor
                or prepared.get("conversation_id") != key[1] or prepared.get("message_id") != key[2]
                or prepared.get("reply_text") != replies[key] or prepared.get("reply_text_sha256") != digest
                or claimed.get("reply_text_sha256") != digest or claimed.get("update_id") != update
                or prepared.get("update_id") != update or result.get("update_id", update) != update):
            continue
        status = "delivery_ambiguous"
        if history[-1].event_type == "TELEGRAM_REPLY_DELIVERED":
            if result.get("update_id") != update or not re.fullmatch(
                    rf"telegram:{sender}:[1-9][0-9]*", str(result.get("provider_message_id"))):
                continue
            status = "delivery_acknowledged"
        elif history[-1].event_type != "TELEGRAM_DELIVERY_AMBIGUOUS":
            continue
        outcomes[key] = Step(at=_stamp(history[-1].occurred_at), kind="telegram", status=status, index=0, action="")
    for key, step in outcomes.items():
        markers[key].append(step)


def _finish(steps: list[Step]) -> tuple[str, str]:
    latest = {(s["kind"], s["index"]): s["status"] for s in steps}
    if ("stop", 0) in latest:
        return "stopped", "Een stop is gevraagd. Een eerder gestarte actie kan nog aflopen."
    reply = latest.get(("reply", 0))
    if reply:
        if latest.get(("telegram", 0)) == "delivery_ambiguous":
            return reply, "De bezorging via Telegram is onzeker. Controleer het gesprek vóór een nieuwe poging."
        if latest.get(("telegram", 0)) == "delivery_acknowledged":
            return reply, ("Telegram bevestigde de bezorging. Controleer de mislukte stap apart."
                           if _FAILED.intersection(latest.values()) else "Telegram heeft het antwoord geaccepteerd.")
        if _FAILED.intersection(latest.values()):
            return reply, "Er is een antwoord vastgelegd. Controleer de mislukte stap apart."
        return reply, ("Eva koos voor een stille afronding." if reply == "silent"
                       else "Antwoord vastgelegd. Ontvangst en uitvoering zijn daarmee nog niet bevestigd.")
    if any(v in {"admitted", "prepared", "dispatch_admitted", "dispatched"} for v in latest.values()):
        return "open", "Controleer de nog open stap vóór een nieuwe poging."
    if _FAILED.intersection(latest.values()):
        return "failed", "Controleer de fout en het resultaat vóór een nieuwe poging."
    return "open", "Er is nog geen antwoord vastgelegd."


def _unanswered(conn: sa.Connection, owner: PostgresOwnerInitiatives,
                history: tuple[PreferenceExchange, ...], channels: tuple[str, ...]) -> set[_Key]:
    """An interrupted private request may never reach retention. Expose status only.

    The original owner's bound dashboard or exact private Telegram chat is required.
    Never reconstruct erased text from another source or infer who spoke on a wall device.
    """
    from eva.adapters.postgres.memory_outbox import PostgresMemoryOutbox

    candidates = {"conversation:" + t.message_id: t for t in history
                  if not t.text and t.channel in channels and
                  (t.principal_id == str(owner._owner) or t.principal_id == t.channel)}
    if not candidates:
        return set()
    retain = {k: PostgresMemoryOutbox._thread_id(f"{t.channel}:exchange:{t.message_id}")
              for k, t in candidates.items()}
    e = operational_events.c
    scoped = sa.and_(e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id)
    unavailable = set(conn.scalars(sa.select(e.thread_id).where(scoped, sa.or_(
        e.thread_id.in_(tuple(retain.values())), sa.and_(e.thread_id.in_(tuple(candidates)), e.sequence > 1)))))
    data = e.payload["data"]
    rows = conn.scalars(sa.select(e.thread_id).where(scoped, e.thread_id.in_(tuple(candidates)),
        e.sequence == 1, e.event_type == "INGRESS_COMMITTED", e.checkpoint_id == e.thread_id + ":ingress",
        *(sa.not_(data.has_key(field)) for field in ("origin", "project_id", "observation_binding",
            "content_erasure", "content_compaction", "reply_context_sha256", "media_context_sha256"))))
    return {(t.principal_id, t.channel, t.message_id) for k in rows
            if k not in unavailable and retain[k] not in unavailable for t in (candidates[k],)}


def _completions(value: object, start: datetime, now: datetime) -> tuple[list[Step], dict[str, int], datetime] | None:
    """Only show a host observation, never synthesize admission, dispatch or proof events."""
    if not isinstance(value, dict):
        return None
    rows, fractions = value.get("completions"), value.get("fractions")
    if (not isinstance(rows, list) or len(rows) > 256
            or not isinstance(fractions, dict) or len(fractions) > 512):
        return None
    steps: list[Step] = []
    try:
        finished = datetime.fromisoformat(value["completed_at"])
        if finished.tzinfo != UTC or not start <= finished <= now:
            return None
        for item in rows:
            if not isinstance(item, dict):
                return None
            at = datetime.fromisoformat(item["at"])
            slot, ms, status = item["index"], item["elapsed_ms"], item["status"]
            if (at.tzinfo != UTC or not start <= at <= finished
                    or type(slot) is not int or not 1 <= slot <= 256 or (steps and slot <= steps[-1]["index"])
                    or type(ms) is not int or not 0 <= ms < 2**53
                    or status not in _FAILED | {"proof_recorded"}):
                return None
            name = _ACTION_BY_HASH.get(item["action_sha256"], "")
            steps.append(Step(at=_stamp(at), kind="tool", status=status, index=slot, action=_tool_name(name),
                              elapsed_ms=ms))
    except (ValueError, KeyError, TypeError):
        return None
    return steps, fractions, finished


def traces(conn: sa.Connection, owner: PostgresOwnerInitiatives, principals: set[str], now: datetime,
           private: set[_Key], *, before: datetime | None = None) -> list[Trace]:
    """Caller holds owner._authorize in this transaction and supplies its current _private_sources."""
    if str(owner._owner) not in principals:
        return []
    aliases = principals - {str(owner._owner)}
    if len(aliases) > 1 or any(not re.fullmatch("telegram:[1-9][0-9]*", p) for p in aliases):
        return []
    reader = PostgresOwnerMemorySources(owner._engine, tenant_id=owner._tenant_id, installation_id=owner._installation_id,
        owner=owner._owner, binding=owner._binding, authority_scope=owner._authority)
    cutoff = now + timedelta(microseconds=1)
    channels = (f"dashboard:{owner._binding}", *aliases)
    history = _read(conn, reader, channels, "", now, min(before, cutoff) if before else cutoff,
                    for_reuse=False, query_text="")
    incomplete = _unanswered(conn, owner, history, channels)
    turns: dict[_Key, PreferenceExchange] = {}
    for turn in reversed(history):
        key = (turn.principal_id, turn.channel, turn.message_id)
        if (key in private and turn.text) or key in incomplete:
            turns[key] = turn
            if len(turns) == 30:
                break
    if not turns:
        return []
    direct: dict[_Key, list[Step]] = {}
    fractions: dict[_Key, dict[str, int]] = {}
    final: dict[_Key, Step] = {}
    e = operational_events.c
    durations: dict[_Key, dict[str, int]] = {}
    replies: dict[_Key, str] = {}
    for row in conn.execute(sa.select(e.thread_id, e.occurred_at, e.payload, e.payload_sha256).where(
            e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id,
            e.event_type == "REPLY_COMMITTED", e.sequence > 1, e.occurred_at <= now,
            e.thread_id.in_(["conversation:" + k[2] for k in turns]), e.checkpoint_id == e.thread_id + ":reply")):
        data = memory_engine().retention_event_data(row)
        if not data or data.get("kind") != "conversation_reply" or data.get("project_id") is not None:
            continue
        actor, channel, message = data.get("principal_id"), data.get("conversation_id"), data.get("message_id")
        if not isinstance(actor, str) or not isinstance(channel, str) or not isinstance(message, str):
            continue
        key = actor, channel, message
        text, mode = data.get("text"), data.get("response_mode", "reply")
        if (key not in turns or key in incomplete or row.thread_id != "conversation:" + key[2] or row.occurred_at < turns[key].at
                or mode not in ("reply", "silent") or not isinstance(text, str)
                or data.get("text_sha256") != sha256(text.encode()).hexdigest()):
            continue
        replies[key] = text if mode == "reply" else ""
        at = row.occurred_at
        if timing := _completions(data.get("action_timing"), turns[key].at, now):
            direct[key], fractions[key], at = timing
            times = data["action_timing"].get("durable_ms")
            if isinstance(times, dict) and len(times) <= 256:
                durations[key] = times
        final[key] = Step(at=_stamp(at), kind="reply", index=0, action="",
                          status="reply_committed" if mode == "reply" else "silent")
    markers = _markers(conn, owner, now, turns, fractions)
    for key, step in final.items():
        durable = {s["index"] for s in markers[key] if s["kind"] == "tool"}
        markers[key].extend(s for s in direct.get(key, []) if s["index"] not in durable)
        for s in markers[key]:
            if (s["kind"] == "tool" and s["index"] in durable and s["action"]
                    and s["status"] in _FAILED | {"proof_recorded"}):
                duration_id = str(s["index"]) + ":" + sha256(s["action"].encode()).hexdigest()
                ms = durations.get(key, {}).get(duration_id)
                if type(ms) is int and 0 <= ms < 2**53:
                    s["elapsed_ms"] = ms
        markers[key].append(step)
    _telegram(conn, owner, now, turns, replies, markers)
    traces_out: list[Trace] = []
    order = {"admitted": 0, "prepared": 1, "dispatch_admitted": 2, "dispatched": 3}
    for key, turn in turns.items():
        # Durable tool admission can carry the original ingress time. A later
        # slot cannot precede an earlier completion. Never rewrite its stamp.
        after: dict[int, datetime] = {}
        if key in direct:
            floor = turn.at
            for event in sorted((s for s in markers[key] if s["kind"] == "tool"), key=lambda s: s["index"]):
                after.setdefault(event["index"], floor)
                floor = max(floor, datetime.fromisoformat(event["at"]))
        steps = sorted(markers[key], key=lambda s: (s["kind"] == "telegram", s["kind"] == "reply",
            max(datetime.fromisoformat(s["at"]), after.get(s["index"], turn.at) if s["kind"] == "tool" else turn.at),
            s["index"], order.get(s["status"], 4)))
        status, hint = _finish(steps)
        if len(steps) > 256:
            hint = "Alleen de laatste 256 stappen zijn zichtbaar. " + hint
        question, answer = _display(turn.text or "", replies.get(key, ""))
        if key in incomplete:
            question, answer = "", ""
            hint = "Alleen procesgegevens beschikbaar. " + hint
        traces_out.append(Trace(id=canonical_sha256([owner._tenant_id, owner._installation_id, *key]),
            at=_stamp(turn.at), channel=turn.channel.split(":", 1)[0], question=question, answer=answer,
            steps=steps[-256:], status=status, next_step=hint))
    return traces_out

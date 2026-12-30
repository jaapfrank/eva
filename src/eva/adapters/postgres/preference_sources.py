"""Read a bounded private conversation window, leaving gaps where evidence expired."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import hashlib

import sqlalchemy as sa

from eva.adapters.postgres.memory_outbox import (
    PostgresMemoryOutbox, conversation_memory_document_from_outbox_data,
)
from eva.adapters.postgres.operational_timeline import (
    PostgresOperationalTimeline, operational_checkpoints, operational_events,
)
from eva.adapters.postgres.people_memory_overview import (
    PostgresOwnerMemorySources, require_private_owner_binding,
)
from eva.application.conversation import ConversationTurn
from eva.application.guest_conversation import guest_turn
from eva.application.memory import ConversationMemoryDocument, RecallCurrentFacts
from eva.application.people_memory_overview import PeopleMemoryOverviewError
from eva.application.preference_feedback import PreferenceExchange, possible_reuse
from eva.contracts.canonical_json import canonical_sha256


def _data(row):
    if row is None:
        return None
    if canonical_sha256(row.payload) != bytes(row.payload_sha256).hex():
        raise PeopleMemoryOverviewError("private preference evidence hash differs")
    data = row.payload.get("data")
    if not isinstance(data, dict) or "content_erasure" in data or "content_compaction" in data:
        return None
    return data


def _direct_text(reader, row, question, at, now):
    data = _data(row)
    if not data or not question or "audience" not in data:
        return None
    if any(question.get(key) is not None for key in (
            "origin", "project_id", "observation_binding", "media_context_sha256", "reply_context_sha256")):
        return None
    doc = conversation_memory_document_from_outbox_data(data)
    text = question.get("text")
    if (not isinstance(doc, ConversationMemoryDocument) or doc.retention_mode != "dream"
            or doc.audience.kind != "private_person" or doc.audience.principal_id != doc.principal_id
            or doc.trust != "direct_user" or doc.privacy_class != "internal" or doc.project_id is not None
            or doc.tenant_id != reader._tenant or doc.installation_id != reader._installation
            or doc.principal_id != question["principal_id"] or doc.conversation_id != question["conversation_id"]
            or doc.source_ref != question["message_id"] or doc.evidence_ref != "conversation-reply:" + doc.source_ref
            or doc.document_id != f"{doc.conversation_id}:exchange:{doc.source_ref}"
            or row.occurred_at != at or datetime.fromisoformat(doc.occurred_at) != at
            or (doc.retention_until and datetime.fromisoformat(doc.retention_until) <= now)
            or not isinstance(text, str) or not text.strip() or doc.content != "Gebruiker (directe bron): " + text):
        return None
    return text


def _answer(row, question, at, cutoff):
    data = _data(row)
    if (not data or data.get("kind") != "conversation_reply" or data.get("response_mode", "reply") != "reply"
            or any(data.get(k) != question.get(k) for k in ("principal_id", "conversation_id", "message_id", "project_id"))
            or not at <= row.occurred_at < cutoff):
        return None, None
    text = data.get("text")
    if (not isinstance(text, str) or not text.strip()
            or data.get("text_sha256") != hashlib.sha256(text.encode("utf-8")).hexdigest()):
        return None, None
    return text, row.occurred_at


def _read(conn, reader, channels, message_id, now, cutoff, *, for_reuse, query_text):
    e, c = operational_events.c, operational_checkpoints.c
    scope = reader._scope
    scoped = sa.and_(e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id)
    data = e.payload["data"]
    principal, channel = data["principal_id"].astext, data["conversation_id"].astext
    private = sa.and_(principal == str(reader._owner),
                      sa.or_(channel.in_(channels), channel.startswith("voice:")))
    if len(channels) == 2:
        private = sa.or_(private, sa.and_(principal == channels[1], channel == channels[1]))
    # Limit the original ingresses first. Filtering on outbox status before the
    # limit would splice a later acknowledgement onto the wrong question.
    window = (sa.select(e.thread_id, e.occurred_at, e.payload, e.payload_sha256,
                         data["message_id"].astext.label("message_id"), channel.label("channel"),
                         principal.label("principal_id"))
        .where(scoped, e.event_type == "INGRESS_COMMITTED", e.sequence == 1,
               e.occurred_at >= now - timedelta(days=14), e.occurred_at < cutoff,
               data["kind"].astext == "conversation_ingress", private,
               data["project_id"].astext.is_(None), data["message_id"].astext != message_id,
               e.thread_id == sa.literal("conversation:") + data["message_id"].astext)
        .order_by(e.occurred_at.desc(), e.thread_id).limit(64))
    if for_reuse:
        # Keep the exact window, including gaps. Most questions have no prior
        # confirmed adjustment, so avoid decoding 64 full checkpoint payloads.
        preview = conn.execute(window.with_only_columns(e.thread_id, data["text"])).all()
        if not possible_reuse((text for _, text in reversed(preview)), query_text):
            return ()
        # A match is only a hint. Fetch every proof within the same snapshot.
        window = window.where(e.thread_id.in_([thread for thread, _ in preview]))
    rows = conn.execute(window).all()
    if not rows:
        return ()
    # Resolve exact indexed thread keys in bulk, in the same authority snapshot.
    # Timestamps have second precision. Equal-time messages in one channel
    # cannot be ordered by their random thread identifiers.
    counts = Counter((r.channel, r.occurred_at) for r in rows)
    ingresses = {r.thread_id: _data(r) for r in rows if counts[r.channel, r.occurred_at] == 1}
    keys = {r.thread_id: PostgresMemoryOutbox._thread_id(f"{r.channel}:exchange:{r.message_id}")
            for r in rows if ingresses.get(r.thread_id)}
    texts, answers = {}, {}
    if keys:
        memories = conn.execute(sa.select(e.thread_id, e.occurred_at, e.payload, e.payload_sha256)
            .select_from(operational_events.join(operational_checkpoints, sa.and_(
                e.tenant_id == c.tenant_id, e.installation_id == c.installation_id, e.thread_id == c.thread_id)))
            .where(scoped, e.event_type == "MEMORY_RETAIN_QUEUED", e.sequence == 1,
                   e.thread_id.in_(tuple(keys.values())),
                   # Zero extracted facts or a retention retry do not erase a direct reply.
                   c.phase.in_(("memory_queued", "memory_retaining", "memory_retry", "memory_retained",
                                "memory_not_selected", "memory_needs_help")),
                   sa.not_(data.has_key("content_erasure")), sa.not_(data.has_key("content_compaction")),
                   sa.or_(data["retention_until"].astext.is_(None),
                          data["retention_until"].astext > now.strftime("%Y-%m-%dT%H:%M:%SZ"))))
        sources = {r.thread_id: r for r in memories}
        for row in rows:
            key = row.thread_id
            if key in keys:
                text = _direct_text(reader, sources.get(keys[key]), ingresses[key], row.occurred_at, now)
                if text is not None:
                    texts[key] = text
    if texts:
        replies = conn.execute(sa.select(e.thread_id, e.occurred_at, e.payload, e.payload_sha256)
            .where(scoped, e.event_type == "REPLY_COMMITTED", e.thread_id.in_(tuple(texts)),
                   e.occurred_at < cutoff, e.checkpoint_id == e.thread_id + sa.literal(":reply")))
        answers = {r.thread_id: r for r in replies}
    result = []
    for row in reversed(rows):
        reply, replied_at = _answer(answers.get(row.thread_id), ingresses.get(row.thread_id), row.occurred_at, cutoff)
        result.append(PreferenceExchange(message_id=row.message_id, channel=row.channel, text=texts.get(row.thread_id),
                                         reply=reply, at=row.occurred_at, replied_at=replied_at,
                                         principal_id=row.principal_id))
    return tuple(result)


def preference_sources(reader: PostgresOwnerMemorySources, turn: ConversationTurn | RecallCurrentFacts, *,
                       now: datetime, for_reuse: bool = False) -> tuple[PreferenceExchange, ...]:
    """Only direct, still-retained testimony for the current authenticated person."""
    if (guest_turn(turn) or turn.project_id is not None or not turn.conversation_id
            or turn.audience.kind != "private_person"):
        return ()
    if isinstance(turn, RecallCurrentFacts):
        if (turn.query_purpose != "conversation_reply" or "internal" not in turn.allowed_privacy_classes
                or turn.subject_ids != (turn.principal_id,)
                or turn.scope != {"kind": "person", "principal_id": turn.principal_id}):
            return ()
        message_id, stamp = turn.recall_id.removeprefix("conversation:"), turn.requested_valid_at
    else:
        if turn.observation_binding is not None:
            return ()
        message_id, stamp = turn.message_id, turn.occurred_at
    if now.utcoffset() != timedelta(0):
        raise ValueError("private preference source clock must be UTC")
    cutoff = min(now, datetime.fromisoformat(stamp))
    channels = reader._private_channels(turn)
    if not channels or cutoff <= now - timedelta(days=14):
        return ()
    with reader._engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn, conn.begin():
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        PostgresOperationalTimeline(reader._engine, reader._authority_scope)._scope(conn)
        authority = require_private_owner_binding(conn, scope=reader._authority_scope, owner=reader._owner,
                                                  binding=reader._binding, now=now)
        if (authority.provider_id, authority.channel_id) not in {
                ("telegram", "private"), ("eva-dashboard", "owner-local")}:
            return ()
        PostgresOperationalTimeline(reader._engine, reader._scope)._scope(conn)
        result = _read(conn, reader, channels, message_id, now, cutoff, for_reuse=for_reuse,
                       query_text=turn.query_text if isinstance(turn, RecallCurrentFacts) else turn.text)
    return result if channels == reader._private_channels(turn) else ()

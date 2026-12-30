"""Read a bounded private conversation window, leaving gaps where evidence expired."""
from __future__ import annotations

from datetime import datetime, timedelta

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import (
    PostgresOperationalTimeline, operational_checkpoints, operational_events,
)
from eva.adapters.postgres.people_memory_overview import (
    PostgresOwnerMemorySources, require_private_owner_binding,
)
from eva.application.conversation import ConversationTurn
from eva.application.guest_conversation import guest_turn
from eva.application.memory import RecallCurrentFacts
from eva.application.preference_feedback import PreferenceExchange, possible_reuse
from eva.application.task_runtime import engine as memory_engine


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

    def load_memories(threads):
        # Rust supplies the exact retained thread ids once, after checking the ingresses.
        return conn.execute(sa.select(e.thread_id, e.occurred_at, e.payload, e.payload_sha256)
            .select_from(operational_events.join(operational_checkpoints, sa.and_(
                e.tenant_id == c.tenant_id, e.installation_id == c.installation_id, e.thread_id == c.thread_id)))
            .where(scoped, e.event_type == "MEMORY_RETAIN_QUEUED", e.sequence == 1,
                   e.thread_id.in_(threads),
                   # Zero extracted facts or a retention retry do not erase a direct reply.
                   c.phase.in_(("memory_queued", "memory_retaining", "memory_retry", "memory_retained",
                                "memory_not_selected", "memory_needs_help")),
                   sa.not_(data.has_key("content_erasure")), sa.not_(data.has_key("content_compaction")),
                   sa.or_(data["retention_until"].astext.is_(None),
                          data["retention_until"].astext > now.strftime("%Y-%m-%dT%H:%M:%SZ"))))

    native = memory_engine()
    admitted = native.retention_preference_rows(reader, rows, now, load_memories)
    answers = {}
    if admitted:
        replies = conn.execute(sa.select(e.thread_id, e.occurred_at, e.payload, e.payload_sha256)
            .where(scoped, e.event_type == "REPLY_COMMITTED", e.thread_id.in_(tuple(admitted)),
                   e.occurred_at < cutoff, e.checkpoint_id == e.thread_id + sa.literal(":reply")))
        answers = {r.thread_id: r for r in replies}
    return native.retention_preference_replies(reversed(rows), admitted, answers, cutoff)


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

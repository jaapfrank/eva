"""Private, read-only replay on Eva's existing house clock, outside the conversation path."""
from dataclasses import replace
from datetime import datetime, UTC, timedelta
import logging
import threading
import time
from types import SimpleNamespace

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import operational_events
from eva.application.outcome_learning import Case, REVISIT, service_case
from eva.bootstrap.dashboard_learning import _data, _principals
from eva.bootstrap.dashboard_work_context import owner_turn
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
from eva.operations.aide2_decisions import scope_key, update
from eva.operations.aide2_engine import Aide2SelfEvolutionEngine


_LOG = logging.getLogger(__name__)
_LOCK = threading.Lock()
_NEXT = 0.0


def _private_sources(conn, owner, principals, now):
    """Match the retained private audience, not just the sender of a group turn."""
    from eva.contracts.timestamps import format_required_utc_timestamp
    from eva.adapters.postgres.operational_timeline import operational_checkpoints
    m, c = operational_events.alias("retained"), operational_checkpoints.alias("retention")
    doc = m.c.payload["data"]
    identity = doc["principal_id"].astext
    channel = doc["conversation_id"].astext
    aliases = principals - {str(owner._owner)}
    personal = sa.and_(identity == str(owner._owner), sa.or_(
        channel == f"dashboard:{owner._binding}", channel.startswith("voice:"), channel.in_(aliases)))
    statement = sa.select(identity, channel, doc["source_ref"].astext).select_from(m.join(c, sa.and_(
        m.c.tenant_id == c.c.tenant_id, m.c.installation_id == c.c.installation_id,
        m.c.thread_id == c.c.thread_id))).where(
        m.c.tenant_id == owner._scope.tenant_id, m.c.installation_id == owner._scope.installation_id,
        m.c.event_type == "MEMORY_RETAIN_QUEUED", m.c.sequence == 1, m.c.occurred_at.between(now - timedelta(days=14), now),
        m.c.thread_id.startswith("memory-retain:"), sa.not_(doc.has_key("content_erasure")),
        c.c.phase.in_(("memory_queued", "memory_retaining", "memory_retry", "memory_retained",
                       "memory_needs_help", "memory_not_selected")),
        doc["audience"]["kind"].astext == "private_person", doc["audience"]["principal_id"].astext == identity,
        doc["tenant_id"].astext == owner._tenant_id, doc["installation_id"].astext == owner._installation_id,
        sa.or_(personal, sa.and_(identity.in_(aliases), channel == identity)),
        sa.not_(channel.startswith("telegram:-")),
        sa.or_(doc["retention_until"].astext.is_(None),
               doc["retention_until"].astext > format_required_utc_timestamp(now.replace(microsecond=0))))
    return {tuple(row) for row in conn.execute(statement.order_by(m.c.occurred_at.desc()).limit(1024))}


def _private_source(data, private):
    return sa.tuple_(data["principal_id"].astext, data["conversation_id"].astext,
                     data["message_id"].astext).in_(private)


def _compacted_tool_events(conn, owner, private, now) -> set[bytes]:
    """Authorize only the technical replay of a still-bound, compacted exchange."""
    from eva.adapters.postgres.operational_timeline import operational_checkpoints
    from eva.application.memory_source_lifecycle import compacted_private_memory_source_from_data
    from eva.adapters.postgres.memory_outbox import PostgresMemoryOutbox
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.application.conversation import ConversationConflict
    from eva.contracts.timestamps import format_required_utc_timestamp

    approved: set[bytes] = set()
    if not private:
        return approved
    m, q, r = (operational_events.alias(k) for k in ("source", "question", "answer"))
    doc, question, reply = (x.c.payload["data"] for x in (m, q, r))
    c = operational_checkpoints.alias("completed_source")
    a = operational_events.alias("tool").c
    admitted = sa.select(a.payload["data"]["source_message_id"].astext).where(
        a.tenant_id == owner._scope.tenant_id, a.installation_id == owner._scope.installation_id,
        a.event_type == "TOOL_REQUEST_ADMITTED", a.occurred_at.between(now - timedelta(days=14), now))
    proof = doc["content_compaction"]
    stmt = sa.select(m.c.payload, m.c.payload_sha256, m.c.thread_id, q.c.occurred_at,
        q.c.payload, q.c.payload_sha256, r.c.payload, r.c.payload_sha256).select_from(
        m.join(c, sa.and_(m.c.tenant_id == c.c.tenant_id, m.c.installation_id == c.c.installation_id,
                          m.c.thread_id == c.c.thread_id))
        .join(q, sa.and_(q.c.tenant_id == m.c.tenant_id, q.c.installation_id == m.c.installation_id,
            q.c.thread_id == sa.literal("conversation:") + doc["source_ref"].astext))
        .join(r, sa.and_(r.c.tenant_id == q.c.tenant_id, r.c.installation_id == q.c.installation_id,
                         r.c.thread_id == q.c.thread_id))).where(
        m.c.tenant_id == owner._scope.tenant_id, m.c.installation_id == owner._scope.installation_id,
        m.c.event_type == "MEMORY_RETAIN_QUEUED", m.c.sequence == 1, m.c.occurred_at == q.c.occurred_at,
        q.c.occurred_at.between(now - timedelta(days=14), now), r.c.occurred_at.between(q.c.occurred_at, now),
        c.c.phase.in_(("memory_retained", "memory_not_selected")), c.c.status == "completed",
        sa.or_(doc["retention_until"].astext.is_(None),
               doc["retention_until"].astext > now.strftime("%Y-%m-%dT%H:%M:%SZ")),
        doc["source_ref"].astext.in_(admitted),
        doc.has_key("content_compaction"), ~doc.has_key("content"), ~doc.has_key("content_erasure"),
        _private_source(question, private), q.c.event_type == "INGRESS_COMMITTED", q.c.sequence == 1,
        r.c.event_type == "REPLY_COMMITTED", r.c.sequence > 1, q.c.checkpoint_id == q.c.thread_id + ":ingress",
        r.c.checkpoint_id == r.c.thread_id + ":reply", question["kind"].astext == "conversation_ingress",
        reply["kind"].astext == "conversation_reply", sa.func.coalesce(reply["response_mode"].astext, "reply") == "reply",
        *(question[k].astext.is_(None) for k in ("origin", "observation_binding", "reply_context_sha256", "media_context_sha256")),
        *(sa.and_(~d.has_key("text"), ~d.has_key("content_erasure"), d["project_id"].astext.is_(None),
            d["content_compaction"] == proof, d["message_id"].astext == doc["source_ref"].astext,
            d["conversation_id"].astext == doc["conversation_id"].astext,
            d["principal_id"].astext == doc["principal_id"].astext) for d in (question, reply)))
    for row in conn.execute(stmt):
        try:
            source = compacted_private_memory_source_from_data(_data(row))
            if (source.tenant_id != owner._tenant_id or source.installation_id != owner._installation_id
                    or source.privacy_class != "internal" or source.evidence_ref != "conversation-reply:" + source.source_ref
                    or source.occurred_at != format_required_utc_timestamp(row.occurred_at)
                    or source.content_compaction.compacted_at > now.strftime("%Y-%m-%dT%H:%M:%SZ")
                    or row.thread_id != PostgresMemoryOutbox._thread_id(source.document_id)):
                continue
            for payload, digest in ((row[4], row[5]), (row[6], row[7])):
                data = _data(SimpleNamespace(payload=payload, payload_sha256=digest))
                PostgresConversationJournal._require_compacted_content(data)
            approved.update((bytes(row[5]), bytes(row[7])))
        except (ConversationConflict, ValueError, RuntimeError):
            continue
    return approved


def _observations(conn, owner, principals, now, private, compacted=()):
    # Join retained owner ingress to the exact admitted step. Never read conversation text.
    a, b, i = (operational_events.alias(k) for k in ("admission", "verification", "ingress"))
    admitted, ingress = a.c.payload["data"], i.c.payload["data"]
    stmt = sa.select(b.c.payload, b.c.payload_sha256,
                     admitted["source_message_id"].astext.label("source_message")).select_from(a.join(b, sa.and_(
        a.c.thread_id == b.c.thread_id, b.c.tenant_id == a.c.tenant_id,
        b.c.installation_id == a.c.installation_id, b.c.sequence > a.c.sequence
    )).join(i, sa.and_(
        i.c.tenant_id == a.c.tenant_id, i.c.installation_id == a.c.installation_id,
        i.c.thread_id == sa.literal("conversation:") + admitted["source_message_id"].astext,
        ingress["message_id"].astext == admitted["source_message_id"].astext,
        ingress["conversation_id"].astext == admitted["conversation_id"].astext,
        ingress["principal_id"].astext == admitted["principal_id"].astext,
    ))).where(a.c.tenant_id == owner._scope.tenant_id, a.c.installation_id == owner._scope.installation_id,
        a.c.event_type == "TOOL_REQUEST_ADMITTED", b.c.event_type == "STATE_VERIFIED",
        i.c.event_type == "INGRESS_COMMITTED", _private_source(ingress, private), ingress["kind"].astext == "conversation_ingress",
        ingress["project_id"].astext.is_(None), ingress["observation_binding"].astext.is_(None),
        ingress["origin"].astext.is_(None), sa.not_(ingress.has_key("content_erasure")),
        sa.or_(~ingress.has_key("content_compaction"), i.c.payload_sha256.in_(compacted)), admitted["principal_id"].astext.in_(principals),
        b.c.occurred_at <= now, a.c.occurred_at >= now - timedelta(days=14),
        b.c.payload["data"]["proof"]["evidence"]["source"].astext.in_(
            ("home_assistant_api_response", "mcp_gateway_invocation_response", "mcp_gateway_read"))
    ).order_by(b.c.occurred_at.desc(), b.c.event_id.desc()).limit(384)
    cases, groups = [], {}
    for row in conn.execute(stmt):
        observed = _data(row)["proof"]["evidence"]["observation"]
        case = service_case(observed)
        if case is not None:
            # Never persist an identifier. A turn with many calls is one independent request.
            group = groups.setdefault(row.source_message, len(groups))
            cases.append(replace(case, group=group))
    return cases


def _clarifications(conn, owner, principals, now, private, practice=None, compacted=None):
    """Classify only consecutive private question, reply and correction events.

    Keep invalid rows in the window as gaps. Filtering first would attach a
    correction to a different exchange after erasure, silence or interruption.
    PostgreSQL returns only the closed signal name, never the source text.
    """
    from eva.adapters.postgres.operational_timeline import operational_checkpoints

    if not private:
        return []
    e = operational_events.c
    data = e.payload["data"]
    actor, channel = data["principal_id"].astext, data["conversation_id"].astext
    message, text = data["message_id"].astext, data["text"].astext

    def digest(value):
        return sa.func.encode(sa.func.sha256(sa.func.convert_to(value, "UTF8")), "hex")

    # A retained model inference referencing this message cannot stand in for
    # the user's own direct document. Require the exact exchange and its phase.
    m, c = operational_events.alias("exchange"), operational_checkpoints.alias("retention")
    doc = m.c.payload["data"]
    document = channel + ":exchange:" + message
    retained = sa.exists(sa.select(1).select_from(m.join(c, sa.and_(
        m.c.tenant_id == c.c.tenant_id, m.c.installation_id == c.c.installation_id,
        m.c.thread_id == c.c.thread_id))).where(
        m.c.tenant_id == e.tenant_id, m.c.installation_id == e.installation_id,
        m.c.thread_id == sa.literal("memory-retain:") + digest(document),
        m.c.event_type == "MEMORY_RETAIN_QUEUED", m.c.sequence == 1, m.c.occurred_at == e.occurred_at,
        c.c.phase.in_(("memory_queued", "memory_retaining", "memory_retry", "memory_retained",
                       "memory_needs_help", "memory_not_selected")),
        doc["kind"].astext == "hindsight_memory_document", doc["document_id"].astext == document,
        doc["tenant_id"].astext == owner._tenant_id, doc["installation_id"].astext == owner._installation_id,
        doc["principal_id"].astext == actor, doc["conversation_id"].astext == channel,
        doc["audience"]["kind"].astext == "private_person", doc["audience"]["principal_id"].astext == actor,
        doc["project_id"].astext.is_(None), doc["trust"].astext == "direct_user",
        doc["privacy_class"].astext == "internal", doc["retention_mode"].astext == "dream",
        doc["source_ref"].astext == message, doc["evidence_ref"].astext == sa.literal("conversation-reply:") + message,
        doc["content"].astext == sa.literal("Gebruiker (directe bron): ") + text,
        sa.not_(doc.has_key("content_erasure")), sa.not_(doc.has_key("content_compaction")),
        sa.or_(doc["retention_until"].astext.is_(None),
               doc["retention_until"].astext > now.strftime("%Y-%m-%dT%H:%M:%SZ"))))

    intact = sa.and_(e.thread_id == sa.literal("conversation:") + message,
        sa.not_(data.has_key("content_erasure")), sa.not_(data.has_key("content_compaction")),
        data["project_id"].astext.is_(None), sa.func.btrim(text) != "")
    question = sa.and_(intact, e.event_type == "INGRESS_COMMITTED", e.sequence == 1,
        e.checkpoint_id == e.thread_id + ":ingress", data["kind"].astext == "conversation_ingress",
        *(data[key].astext.is_(None) for key in ("origin", "observation_binding",
                                                "reply_context_sha256", "media_context_sha256")),
        _private_source(data, private), retained)
    reply = sa.and_(intact, e.event_type == "REPLY_COMMITTED", e.sequence > 1,
        e.checkpoint_id == e.thread_id + ":reply", data["kind"].astext == "conversation_reply",
        sa.func.coalesce(data["response_mode"].astext, "reply") == "reply",
        data["text_sha256"].astext == digest(text))
    signal = sa.case(*[(sa.func.btrim(text).op("~*")(pattern), name)
                       for name, pattern in REVISIT.items()], else_=None)
    # A reply may share its own question's timestamp. Simultaneous distinct
    # threads cannot be ordered by a random identifier.
    stamp = (actor, channel, e.occurred_at)
    certain = sa.func.min(e.thread_id).over(partition_by=stamp) == sa.func.max(e.thread_id).over(partition_by=stamp)
    # Never infer a correction from compacted text. Only a technical step
    # and its completion time may use independently verified metadata.
    if compacted is None:
        compacted = _compacted_tool_events(conn, owner, private, now) if practice is not None else ()
    archived = e.payload_sha256.in_(compacted)
    step_reply = sa.or_(reply, archived & (e.event_type == "REPLY_COMMITTED"))
    log = sa.select(actor.label("actor"), channel.label("channel"), e.occurred_at, e.thread_id, e.sequence, e.payload_sha256,
        (archived & (e.event_type == "INGRESS_COMMITTED")).label("archived_step"),
        certain.label("certain"), question.label("question"), reply.label("reply"),
        sa.func.max(sa.case((step_reply, data["action_timing"]["completed_at"].astext))).over(
            partition_by=(actor, channel, e.thread_id)).label("finished"),
        sa.func.max(sa.case((step_reply, e.occurred_at))).over(
            partition_by=(actor, channel, e.thread_id)).label("reply_at"),
        sa.case((e.event_type == "INGRESS_COMMITTED", signal)).label("signal")).where(
        e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id,
        e.event_type.in_(("INGRESS_COMMITTED", "REPLY_COMMITTED")),
        e.occurred_at.between(now - timedelta(days=14), now),
        actor.in_(principals), actor != "guest-room-visitor",
        *(sa.not_(channel.startswith(prefix)) for prefix in ("household:", "telegram:-", "initiative-task:"))
    ).subquery().c
    order = {"partition_by": (log.actor, log.channel),
             "order_by": (log.occurred_at, log.thread_id, log.sequence)}
    prior = sa.select(log.occurred_at, log.thread_id, log.channel, log.signal, log.certain, log.question, log.actor,
        log.payload_sha256, sa.func.lag(log.occurred_at, 2).over(**order).label("asked_at"),
        sa.func.lag(sa.case((log.certain & log.question, log.thread_id)), 2).over(**order).label("asked"),
        sa.func.lag(sa.case((log.certain & log.reply, log.thread_id))).over(**order).label("answered"),
        sa.func.lag(log.finished).over(**order).label("finished"),
        sa.func.lag(log.occurred_at).over(**order).label("answered_at")).subquery().c
    candidates = sa.select(*prior).where(
        prior.signal.is_not(None), prior.certain, prior.question, prior.asked == prior.answered,
        prior.asked != prior.thread_id, prior.answered_at < prior.occurred_at,
    ).order_by(prior.occurred_at.desc(), prior.thread_id)
    from eva.bootstrap.outcome_practice import reply_time
    flags = []
    with conn.execute(candidates.execution_options(yield_per=64)) as rows:
        for row in rows:
            if row.occurred_at - timedelta(minutes=15) <= reply_time(row.answered_at, row.finished) < row.occurred_at:
                flags.append(row)
                if len(flags) == 64:
                    break
    if practice is not None:
        from eva.bootstrap.outcome_practice import samples
        practice.extend(samples(conn, owner, now, log, flags))
    return [Case("clarification", True, (row.signal,)) for row in flags if row.signal in REVISIT]


def collect(runtime, now, *, practice=None):
    service, turn = owner_turn(runtime)
    owner = runtime._owner_initiatives()
    principals = _principals(service)
    if str(owner._owner) != str(service.owner_principal_id):
        raise ValueError("learning owner differs")
    scopes = [scope_key(turn.tenant_id, turn.installation_id, p) for p in principals]
    with owner._engine.begin() as conn:
        owner._authorize(conn, now)
        private = _private_sources(conn, owner, principals, now)
        compacted = _compacted_tool_events(conn, owner, private, now)
        cases = _observations(conn, owner, principals, now, private, compacted)
        cases.extend(_clarifications(conn, owner, principals, now, private, practice, compacted))
    retained = service.store.list_owned(**service._owner, limit=65)
    from eva.adapters.postgres.work_corrections import _thread
    threads = set()
    executions = {}
    # list_owned orders by creation. A later completion must stay out of training.
    for item in sorted(retained, key=lambda row: row.completed_at or now, reverse=True):
        spec = item.spec
        if (type(spec) is not DelegatedDigitalWorkSpec or spec.audience != "private"
                or item.retention_until <= now
                or item.completed_at is None or item.completed_at < now - timedelta(days=14)
                or item.completed_at > now):
            continue
        threads.add(_thread(spec))
        if item.stop_requested_at is not None or item.state not in {"failed", "succeeded", "verified"}:
            continue
        if item.state == "failed" and item.error_code not in {"incomplete_work", "budget_exceeded"}:
            continue
        used = getattr(item.usage, "tool_calls", None)
        ceiling = spec.grant.maximum_tool_calls
        if type(used) is int and 0 <= used <= ceiling:
            # A resume gets a new work_id, but retains the original execution.
            group = executions.setdefault(spec.execution_id, len(executions))
            cases.append(Case("work", item.state == "failed", calls=used, limit=ceiling, group=group))
    # Count instructions only for an authorized retained execution. Do not copy their text.
    e = operational_events.c
    service.validate_authority(turn)
    with owner._engine.begin() as conn:
        owner._authorize(conn, datetime.now(UTC))
        corrections = conn.scalar(sa.select(sa.func.count()).select_from(operational_events).where(
            e.tenant_id == owner._scope.tenant_id, e.installation_id == owner._scope.installation_id,
            e.event_type == "OWNER_WORK_CORRECTION_RECORDED", e.thread_id.in_(threads),
            e.occurred_at.between(now - timedelta(days=14), now))) if threads else 0
    if principals != _principals(service):
        raise RuntimeError("owner aliases changed")
    return scopes, cases, corrections


def run(runtime, root):
    now = datetime.now(UTC)
    practice = []
    scopes, cases, corrections = collect(runtime, now, practice=practice)
    engine = Aide2SelfEvolutionEngine(runtime_root=root)
    engine.sync_practice(practice)
    result = update(engine, engine.mp_dir, scopes, cases, corrections, now)
    _LOG.info("AIDE2 core replay cases=%s before=%s after=%s rules=%s",
              result["cases"], result["before"], result["after"], result["rules"])
    return result


def schedule(runtime_loader, root):
    global _NEXT
    if time.monotonic() < _NEXT or not _LOCK.acquire(blocking=False):
        return

    def work():
        global _NEXT
        try:
            run(runtime_loader(), root)
            _NEXT = time.monotonic() + 300
        except Exception as exc:
            _NEXT = time.monotonic() + 60
            _LOG.warning("AIDE2 core replay unavailable type=%s", type(exc).__name__)
        finally:
            _LOCK.release()

    try:
        threading.Thread(target=work, daemon=True, name="eva-outcome-replay").start()
    except Exception:
        _LOCK.release()
        raise

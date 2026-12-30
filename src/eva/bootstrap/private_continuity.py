"""Bounded recent continuity from the existing verified private memory sources."""
from eva.adapters.postgres.telegram_delivery_authority import TelegramDeliveryAuthority
from datetime import UTC, datetime
import logging
from typing import Any
from eva.application.conversation import ConversationTurn, RecentConversationMessage  # noqa: F401 - native rendering
from eva.application.task_runtime import engine
from eva.contracts.timestamps import parse_utc_timestamp
from eva.application.work_failure_notice import checked_explanation  # noqa: F401 - native rendering

_LOG = logging.getLogger(__name__)


def _reader(runtime, turn):
    sources = getattr(runtime, "private_person_memory_sources", None)
    return sources(turn.principal_id) if callable(sources) else runtime._owner_memory_sources()


def _distinct_exchanges(rows):
    """Collapse only repeated complete (document, state) pairs in the bounded selection."""
    if not isinstance(rows, (tuple, list)) or not 2 <= len(rows) <= 3:
        return rows
    return type(rows)(pair for i, pair in enumerate(rows) if pair not in rows[:i])


def with_private_continuity(runtime, turn, recent):
    """Refresh projections after erasure, revocation or a delayed turn on any channel."""
    native = engine()
    allowed, delivered, recent = native.continuity_filter(turn, recent)
    if not allowed:
        return recent
    now = datetime.now(UTC).replace(microsecond=0)
    if delivered:
        recent = _with_delivered_work(runtime, turn, recent, now=now)
    try:
        read = getattr(_reader(runtime, turn), "recent_channel_exchanges", None)
        if not callable(read):
            return recent
        # The stable merge places external messages before local ties. Nothing
        # at or before the oldest of twelve ordered messages can survive.
        if len(recent) == 12 and all(a.occurred_at <= b.occurred_at for a, b in zip(recent, recent[1:])):
            oldest = recent[0].occurred_at
            if oldest == turn.occurred_at:
                return recent
            found = read(turn, now=now, after=parse_utc_timestamp(oldest))
        else:
            found = read(turn, now=now)
        return native.continuity_window(runtime, turn, recent, _distinct_exchanges(found), False)
    except Exception:
        _LOG.debug("Private channel continuity unavailable")
        return recent


def _with_delivered_work(runtime, turn, recent, *, now):
    """Include acknowledged work in the same bounded conversation, without replay."""
    from eva.application.voice_context import current_voice_context
    # Direct callers must pass the same turn policy before any history read.
    # A Telegram quotation already selects its own result via reply_work_id.
    if current_voice_context() is not None or not engine().continuity_filter(turn, ())[1]:
        return recent
    service = getattr(runtime, '_delegated_work_owner_service', None)
    bindings_loader = getattr(runtime, '_telegram_principal_bindings_loader', None)
    if service is None or not callable(bindings_loader):
        return recent
    try:
        service.validate_authority(turn)
        from eva.adapters.postgres.delegated_work_delivery import PostgresDelegatedWorkDeliveryStore
        authority = TelegramDeliveryAuthority(service.store.engine, service.store.scope, bindings_loader)
        delivery = PostgresDelegatedWorkDeliveryStore(service.store, destination_authority=authority, clock=lambda: now)
        found = delivery.acknowledged_work(**service._owner, turn=turn,
            conversation_id=turn.conversation_id, before=datetime.fromisoformat(turn.occurred_at), now=now)
        service.validate_authority(turn)
        return engine().continuity_delivered(turn, recent, found) if found else recent
    except Exception:
        _LOG.debug('Delivered private work continuity unavailable')
        return recent


def search_private_history(runtime, turn, query_text):
    """Retrieve retained exchanges on demand, without extending initial prompts."""
    if not engine().continuity_allowed(turn):
        return ()
    try:
        reader: Any = _reader(runtime, turn)
        found = reader.search_private_history(
            turn, query_text, now=datetime.now(UTC).replace(microsecond=0), limit=3,
        )
        return engine().continuity_window(runtime, turn, (), _distinct_exchanges(found), True)
    except Exception:
        # Semantic memory remains available when historical source retrieval fails.
        _LOG.debug("Private conversation history search unavailable")
        return ()


def _fragment(text, maximum):
    return engine().continuity_fragment(text, maximum)


def _source_turn(doc):
    return ConversationTurn(
        tenant_id=doc.tenant_id, installation_id=doc.installation_id,
        principal_id=doc.principal_id, conversation_id=doc.conversation_id,
        message_id=doc.source_ref, text=doc.content[:4096],
        occurred_at=doc.occurred_at, audience=doc.audience, project_id=doc.project_id,
    )


def _committed_private_replies(runtime, docs):
    """Read the selected two or three threads together, preserving document order."""
    from types import SimpleNamespace
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal

    if 2 <= len(docs) <= 3:
        try:
            turns = tuple(_source_turn(doc) for doc in docs)
            journals = tuple(runtime._journal(turn) for turn in turns)
            first = journals[0]
            if all(type(journal) is PostgresConversationJournal
                   and journal._engine is first._engine and journal._scope_value == first._scope_value
                   for journal in journals):
                keys = [SimpleNamespace(thread_id=first._thread_id(turn)) for turn in turns]
                # The timeline validates every event digest in this scoped read.
                groups = first._timeline.interest_events(keys)
                replies = []
                for turn, key in zip(turns, keys):
                    try:
                        replies.append(engine().conversation_committed(turn, groups[key.thread_id]))
                    except Exception:
                        # An erased or mismatched reply cannot displace another one.
                        replies.append(None)
                return tuple(replies)
        except Exception:
            # Isolate a malformed source or a failed digest check per thread.
            _LOG.debug("Private replies require individual reads")
    return tuple(_committed_private_reply(runtime, doc) for doc in docs)


def _committed_private_reply(runtime, doc):
    """Read only the journal reply bound to this exact private document."""
    try:
        source_turn = _source_turn(doc)
        return runtime._journal(source_turn).committed_reply(source_turn)
    except Exception:
        # Missing, erased or invalid replies must not obstruct ordinary speech.
        _LOG.debug("Private cross-channel reply unavailable")
        return None


def _exchange_content(runtime, doc, *, before=None, before_exclusive=False, maximum=1800):
    reply = _committed_private_reply(runtime, doc)
    return engine().continuity_content(doc, reply, before, before_exclusive, maximum)


def private_initiative_day_context(runtime, *, now, terms=(), principal=None, through=None):
    """Reuse current authorized day sources before dream consolidation, no retain."""
    try:
        reader = runtime.private_person_memory_sources(principal) if principal else runtime._owner_memory_sources()
        selection = {"terms": terms} if terms else {}
        if through is not None:
            selection["through"] = through
        limit = 1 if terms else 3
        found = reader.recent_private_exchanges(now=now, limit=limit, **selection)
        return engine().continuity_day(_distinct_exchanges(found), now, limit)
    except Exception:
        return {"contract": "EvaPrivateDayContext/v1", "available": False,
            "reason": "current_private_day_context_unavailable", "is_execution_permission": False}


def _day_reference(item):
    return item["principal_id"], item["source_ref"], item["evidence_ref"]


def _current_day_document(reader, item, *, now):
    found = reader.document_reference(*_day_reference(item), now=now, recent_private_exchange=True)
    if found is None:
        return None
    _identifier, doc, _state = found
    return doc if engine().continuity_matches(doc, item) else None


def _current_day_batch(reader, items, now):
    """None means no batch support. A rejected source never falls back to another snapshot."""
    read = getattr(reader, "current_day_documents", None)
    if len(items) < 2 or not callable(read):
        return None
    documents = read(tuple(map(_day_reference, items)), now=now)
    if not isinstance(documents, tuple):
        raise ValueError("private day source response is invalid")
    matches = engine().continuity_matches
    if not all(doc is not None and matches(doc, item) for doc, item in zip(documents, items, strict=True)):
        raise ValueError("private day source changed")
    return documents


def _visible_reply(reply):
    return reply if reply is not None and reply.response_mode == "reply" and reply.text.strip() else None


def private_day_exchange_replies(runtime, items, *, now):
    """For the day view only. Verify each source before the scoped journal batch."""
    reader = getattr(runtime, "_owner_memory_sources", None)
    docs = _current_day_batch(reader(), items, now) if callable(reader) else None
    if docs is None:
        return None
    return tuple(map(_visible_reply, _committed_private_replies(runtime, docs)))


def private_day_exchange_reply(runtime, item, *, now):
    """A first follow-up needs both sides, with independently verified scope."""
    try:
        doc = _current_day_document(runtime._owner_memory_sources(), item, now=now)
        return None if doc is None else _visible_reply(_committed_private_reply(runtime, doc))
    except Exception:
        return None


def private_initiative_day_context_current(runtime, context, *, now):
    """Recheck the exact selected source, including erasure; new messages may arrive."""
    try:
        reader = runtime._owner_memory_sources()
        items = context["sources"]
        if _current_day_batch(reader, items, now) is not None:
            return True
        return all(_current_day_document(reader, item, now=now) is not None for item in items)
    except Exception:
        return False

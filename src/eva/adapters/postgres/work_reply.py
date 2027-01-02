"""Resolve a private reply from receipt identities, never from quoted text."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import re
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.current_catalog import delegated_work_runs as runs
from eva.adapters.postgres.delegated_work_delivery import PostgresDelegatedWorkDeliveryStore, _read as read_destination
from eva.adapters.postgres.telegram_delivery_authority import TelegramDeliveryAuthority
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, operational_events


def _original_message(service, turn):
    """The owner may reply to their request or to Eva's delivered acknowledgement."""
    reference = turn.reply_context.source_ref
    scope = service.conversation_scope
    timeline = PostgresOperationalTimeline(service.store.engine, scope)
    events = operational_events.c
    with service.store.engine.begin() as connection:
        timeline._scope(connection)
        threads = connection.scalars(sa.select(events.thread_id).where(
            events.tenant_id == scope.tenant_id, events.installation_id == scope.installation_id,
            events.event_type == "TELEGRAM_REPLY_DELIVERED",
            events.payload["data"]["provider_message_id"].astext == reference,
        ).limit(2)).all()
    if not threads:
        return reference
    if len(threads) != 1:
        return None
    history = timeline.events(threads[0])
    if not history or history[0].event_type != "TELEGRAM_INGRESS_ADMITTED":
        return None
    message = history[0].payload.get("data")
    delivered = history[-1].payload.get("data")
    if not isinstance(message, dict) or not isinstance(delivered, dict):
        return None
    number, sender = message.get("message_id"), message.get("sender_id")
    if (history[-1].event_type != "TELEGRAM_REPLY_DELIVERED"
            or delivered.get("provider_message_id") != reference
            or delivered.get("update_id") != message.get("update_id")
            or threads[0] != f"telegram-inbound:{message.get('update_id')}"
            or message.get("principal_id") != turn.principal_id
            or type(number) is not int or number < 1 or type(sender) is not int or sender < 1
            or message.get("chat_id") != str(sender) or f"telegram:{sender}" != turn.conversation_id):
        return None
    return f"{turn.conversation_id}:{number}"


class _ReplyRoute:
    """A read-only check of the owner's current unique private bridge, even with sending disabled."""

    receipt_matches = staticmethod(TelegramDeliveryAuthority.receipt_matches)

    def __init__(self, service, turn):
        self.service, self.turn = service, turn

    def validate(self, destination, *, now):
        self.service.validate_authority(self.turn)
        bridge = self.service._private_bridge_principal_loader
        if not callable(bridge) or bridge() != destination.origin_conversation_id:
            raise ValueError("the private Telegram route changed")


def replied_work(service, turn, *, status=False):
    """A collision is ambiguity, never a recency tie-break."""
    if (turn.reply_context is None or turn.audience.kind != "private_person"
            or not turn.conversation_id.startswith("telegram:")):
        return ()
    service.validate_authority(turn)
    original = _original_message(service, turn)
    if original is None:
        return ()
    return _source_work(service, turn, original, status=status)


def preceding_work(service, turn):
    """Only the immediately preceding private question can bind an unquoted follow-up."""
    if turn.reply_context is not None:
        return replied_work(service, turn, status=True)
    service.validate_authority(turn)
    scope = service.conversation_scope
    timeline = PostgresOperationalTimeline(service.store.engine, scope)
    events = operational_events.c
    data = events.payload["data"]
    chat = turn.conversation_id.removeprefix("telegram:")
    if not chat.isdecimal() or not turn.message_id.startswith(turn.conversation_id + ":"):
        return ()
    current = turn.message_id.rsplit(":", 1)[-1]
    if not current.isdecimal():
        return ()
    with service.store.engine.begin() as connection:
        timeline._scope(connection)
        scoped = (events.tenant_id == scope.tenant_id, events.installation_id == scope.installation_id,
                  data["principal_id"].astext == turn.principal_id,
                  events.occurred_at <= datetime.fromisoformat(turn.occurred_at))
        rows = connection.execute(sa.select(
            data["message_id"].astext, events.occurred_at, data["project_id"].astext,
            data.has_key("content_erasure"), data.has_key("content_compaction"),
        ).where(
            *scoped, events.event_type == "INGRESS_COMMITTED",
            data["conversation_id"].astext == turn.conversation_id,
            data["message_id"].astext != turn.message_id,
        ).order_by(events.occurred_at.desc()).limit(2)).all()
        if not rows or any(rows[0][2:]) or not rows[0][0]:
            return ()
        if len(rows) == 2 and rows[0][1] == rows[1][1]:
            return ()
        # Local Telegram replies can bypass the conversation journal. Never
        # jump over such a message, even when it has no stored conversation.
        intervening = connection.scalar(sa.select(sa.literal(True)).where(
            *scoped, events.event_type == "TELEGRAM_INGRESS_ADMITTED",
            data["chat_id"].astext == chat, data["sender_id"].astext == chat,
            data["message_id"].astext != current,
            events.occurred_at >= rows[0][1],
            data["message_id"].astext != rows[0][0].rsplit(":", 1)[-1],
        ).limit(1))
        if intervening:
            return ()
    return _source_work(service, turn, rows[0][0], status=True)


def _current_attempts(rows, turn):
    """Collapse proven retries only for status reads, never for stop or other commands."""
    from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec

    if len(rows) >= 9:
        return ()
    attempts = {}
    requested_at = datetime.fromisoformat(turn.occurred_at)
    if any(type(work.spec) is not DelegatedDigitalWorkSpec or work.updated_at > requested_at for work in rows):
        return ()
    for work in sorted(rows, key=lambda row: row.spec.generation):
        spec = work.spec
        # Admission binds a resume to one immutable execution. Count only its
        # current attempt, never merge siblings from a multi-part request.
        prior = attempts.get(spec.execution_id)
        if prior is not None and (
                spec.generation != prior.spec.generation + 1
                or spec.parent_task_id != prior.spec.work_id
                or spec.source != prior.spec.source
                or spec.source_ingress_sha256 != prior.spec.source_ingress_sha256
                or spec.task != prior.spec.task
                # An expired queued attempt can be superseded without a
                # state change. A started call may still have had an effect.
                or not (prior.state in {"failed", "ambiguous", "needs_help", "stopped"}
                        or (prior.state == "admitted"
                            and work.created_at > datetime.fromisoformat(prior.spec.deadline)))):
            return ()
        attempts[spec.execution_id] = work
    return tuple(attempts.values())


def named_owner_work(service, turn, topic: str, channels: tuple[str, ...]):
    """Resolve a single retained task whose original user request names the subject.

    The work index also searches generated titles and results. Neither is
    sufficient evidence that the speaker meant that task.
    """
    from eva.adapters.postgres.work_source_retention import retained_source_guard
    from eva.application.direct_contact import routing_text

    service.validate_authority(turn)
    now = service.now()
    rows = service.store.list_owned(**service._owner, query=topic, limit=9, retained_at=now)
    pattern = re.compile(r"(?<!\w)" + re.escape(topic) + r"(?!\w)", re.IGNORECASE)
    selected = None
    for work in _current_attempts(rows, turn):
        spec = work.spec
        source = spec.source
        same_owner = source.principal_id == turn.principal_id
        private_bridge = source.conversation_id.startswith("telegram:") and source.principal_id == source.conversation_id
        if source.conversation_id not in channels or not (same_owner or private_bridge):
            return None
        if not pattern.search(spec.task):
            continue
        with retained_source_guard(service, spec, compacted_result=True) as original:
            if original is None:
                # A verified compacted ingress grants no right to restore
                # its words. Only a named retained result may be consulted.
                if (work.state not in {"verified", "succeeded"} or not work.result
                        or not pattern.search(work.title)):
                    return None
            else:
                if original.project_id is not None or original.observation_binding is not None:
                    return None
                if not pattern.search(routing_text(original.text)):
                    continue
            if selected is not None:
                return None
            selected = work
    service.validate_authority(turn)
    return selected


def _source_work(service, turn, original, *, status):
    origin = replace(turn, message_id=original, reply_context=None, reply_context_sha256=None)
    keys = ("tenant_id", "installation_id", "principal_id", "conversation_id", "message_id")
    legacy_id = "work:eva-chat:" + str(uuid5(NAMESPACE_URL, service.command_key(origin)))
    store, now = service.store, service.now()
    # Digital tasks have immutable source identities. Public research deliberately
    # stores no personal context in the spec, so use its private return receipt.
    source = runs.c.spec_payload["source"]
    events = operational_events.c
    private_return = sa.select(events.payload["data"]["work_id"].astext).where(
        events.tenant_id == store.scope.tenant_id, events.installation_id == store.scope.installation_id,
        events.event_type == "DELEGATED_PRIVATE_DESTINATION_BOUND",
        events.payload["data"]["destination"]["origin_message_id"].astext == original,
    )
    with store.delivery_transaction() as connection:
        store.validate_delivery_authority(connection, **service._owner)
        matches = connection.scalars(sa.select(runs.c.work_id).where(
            runs.c.tenant_id == store.scope.tenant_id, runs.c.installation_id == store.scope.installation_id,
            runs.c.owner_principal_id == service.owner_principal_id,
            runs.c.principal_binding_id == service.principal_binding_id,
            runs.c.spec_payload["audience"].astext == "private", runs.c.retention_until > now,
            runs.c.created_at <= now,
            sa.or_(runs.c.work_id == legacy_id, runs.c.work_id.in_(private_return),
                   sa.and_(*(source[key].astext == getattr(origin, key) for key in keys))),
        ).limit(9 if status else 2)).all()
        if status and len(matches) >= 9:
            return ()
        found = []
        for work_id in matches:
            work = store.load_delivery_work(connection, work_id)
            source = getattr(work.spec, "source", None)
            if source is not None:
                if not all(getattr(source, key) == getattr(origin, key) for key in keys):
                    continue
            elif work_id != legacy_id:
                destination = read_destination(connection, store.scope, work.spec)
                if destination is None or not all(
                        getattr(destination, "origin_" + key) == getattr(origin, key) for key in keys):
                    continue
            found.append(work)
    if (turn.reply_context is not None and original == turn.reply_context.source_ref
            and callable(service._private_bridge_principal_loader)):
        # A completion is a separate Telegram message. Its acknowledgement
        # binds exactly one work ID even when siblings share the same ingress.
        delivery = PostgresDelegatedWorkDeliveryStore(store, destination_authority=_ReplyRoute(service, turn),
                                                      clock=service.now)
        completed = delivery.acknowledged_work(**service._owner, conversation_id=turn.conversation_id,
            receipt=original, turn=turn, before=datetime.fromisoformat(turn.occurred_at), now=now)
        if completed:
            if found:
                return ()  # Never break a conflicting source identity tie by recency.
            found.append(completed[0][0])
    service.validate_authority(turn)
    if status and len(found) > 1:
        return _current_attempts(found, turn)
    return tuple(found)

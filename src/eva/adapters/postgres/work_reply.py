"""Resolve a private reply from receipt identities, never from quoted text."""
from __future__ import annotations

from dataclasses import replace
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.current_catalog import delegated_work_runs as runs
from eva.adapters.postgres.delegated_work_delivery import _read as read_destination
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


def replied_work(service, turn):
    """At most two matches. A collision is ambiguity, never a recency tie-break."""
    if (turn.reply_context is None or turn.audience.kind != "private_person"
            or not turn.conversation_id.startswith("telegram:")):
        return ()
    service.validate_authority(turn)
    original = _original_message(service, turn)
    if original is None:
        return ()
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
        ).limit(2)).all()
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
    service.validate_authority(turn)
    return tuple(found)

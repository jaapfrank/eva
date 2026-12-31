"""Bounded, validated PostgreSQL projection for the people/memory cockpit."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import re
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import distinct_on

from sqlalchemy.engine import Engine

from eva.adapters.postgres.memory_outbox import (
    PostgresMemoryOutbox, memory_event_parts, memory_retain_records,
    conversation_memory_document_from_outbox_data,
)
from eva.adapters.postgres.operational_timeline import (
    CheckpointState,
    OperationalTimelineError,
    PostgresOperationalTimeline,
    TimelineEvent,
    TimelineScope,
)
from eva.application.people_memory_overview import (
    DynamicAccountState,
    GroupSharingState,
    HindsightState,
    MemoryFlowState,
    MemoryFlowDiagnostic,
    PeopleMemoryOverview,
    PeopleMemoryOverviewError,
)
from eva.application.cron_schedule import configured_timezone
from eva.application.task_runtime import engine as memory_engine
from eva.application.memory import ConversationMemoryDocument, RecallCurrentFacts
from eva.application.memory_source_lifecycle import (
    CompactedPrivateMemorySource, compacted_private_memory_source_from_data,
)
from eva.application.memory_audience import MemoryAudience, memory_audience_from_wire
from eva.application.human_understanding import (
    MAX_LEARNING_RECORDS, is_human_understanding_reference,
)
from eva.application.telegram_ingress import TelegramPrincipalBindings
from eva.application.people_memory_overview import (
    MemorySource, MemorySourcePage, memory_source_page_request,
)
from eva.adapters.postgres.current_catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    operational_events, operational_checkpoints, external_timeline_scope,
)
from eva.contracts.canonical_json import canonical_sha256


def private_history_window(query: str) -> tuple[str, dict[str, str]]:
    """Parse local calendar bounds without changing ordinary lexical searches."""
    words, bounds = [], {}
    for token in query.split():
        key, _, date = token.partition(":")
        if key not in {"since", "before"} or ":" not in token:
            words.append(token)
            continue
        if key in bounds or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
            raise ValueError("Invalid history date filter")
        zone = configured_timezone()
        midnight = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=zone)
        bounds[key] = midnight.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if not words or ("since" in bounds and "before" in bounds and bounds["since"] >= bounds["before"]):
        raise ValueError("Invalid history window or missing search text")
    return " ".join(words), bounds


def require_private_owner_binding(
    conn: sa.Connection, *, scope: TimelineScope, owner: UUID, binding: UUID, now: datetime,
):
    """Reuse the existing snapshot-local current owner check without row locks."""
    bindings = metadata.tables["eva_core.principal_bindings"]
    people = metadata.tables["eva_core.principals"]
    authority = conn.execute(sa.select(bindings.c.principal_id, bindings.c.provider_id,
                                       bindings.c.channel_id).join(
        people, sa.and_(people.c.tenant_id == bindings.c.tenant_id,
                        people.c.principal_id == bindings.c.principal_id)
    ).where(
        bindings.c.tenant_id == scope.tenant_id,
        bindings.c.principal_binding_id == binding,
        bindings.c.principal_id == owner,
        bindings.c.status == "verified", people.c.status == "active",
        bindings.c.retention_until > now, people.c.retention_until > now,
        bindings.c.verified_at <= now,
    )).one_or_none()
    if authority is None or authority.principal_id != owner:
        raise PeopleMemoryOverviewError("owner memory binding is not current")
    return authority


class PostgresOwnerMemorySources:
    """A bounded projection of existing sources, never a second memory store."""

    def __init__(self, engine: Engine, *, tenant_id: str, installation_id: str,
                 owner: UUID, binding: UUID, authority_scope: TimelineScope,
                 telegram_bindings: TelegramPrincipalBindings | None = None) -> None:
        self._engine = engine
        self._tenant = tenant_id
        self._installation = installation_id
        self._owner = owner
        self._binding = binding
        self._bindings = telegram_bindings
        self._authority_scope = authority_scope
        self._scope = external_timeline_scope(tenant_id, installation_id, "memory scope required")

    def page(self, *, now: datetime, limit: int = 20,
             before: str | None = None) -> MemorySourcePage:
        return self._read(now=now, limit=limit, before=before)

    def document(self, source_id: str, *, now: datetime):
        """Resolve an exact source through the same current owner and audience checks."""
        if not isinstance(source_id, str) or str(UUID(source_id)) != source_id:
            raise ValueError("memory source identity is invalid")
        found = self._read(now=now, limit=1, source_id=source_id)
        if found is None:
            raise LookupError("owner memory source unavailable")
        return found

    @staticmethod
    def _check_reference(values):
        if (not isinstance(values, tuple) or len(values) != 3
                or any(not isinstance(v, str) or not v or len(v) > 1024 for v in values)):
            raise ValueError("memory reference is invalid")

    def document_reference(self, principal_id, source_ref, evidence_ref, *, now,
                           recent_private_exchange: bool = False):
        """Resolve a semantic result to its exact current private source ID."""
        values = (principal_id, source_ref, evidence_ref)
        self._check_reference(values)
        return self._read(now=now, limit=1, _reference_lookup=values,
                          _recent_private_exchanges=recent_private_exchange)

    def current_day_documents(self, references, *, now):
        """Recheck up to three exact sources together, in the caller's order."""
        if not isinstance(references, tuple) or not 1 <= len(references) <= 3:
            raise ValueError("recent private exchange limit is invalid")
        for ref in references:
            self._check_reference(ref)
        keys = tuple(dict.fromkeys(references))
        rows = self._read(now=now, limit=len(keys), _day_references=keys, _recent_private_exchanges=True)
        if not isinstance(rows, tuple):
            raise PeopleMemoryOverviewError("private day source response is invalid")
        matching = {}
        for pair in rows:
            if not isinstance(pair, tuple) or len(pair) != 2 or not isinstance(pair[0], ConversationMemoryDocument):
                raise PeopleMemoryOverviewError("private day source document is invalid")
            doc = pair[0]
            matching[(doc.principal_id, doc.source_ref, doc.evidence_ref)] = doc
        return tuple(matching.get(ref) for ref in references)

    def owner_identity(self, *, now):
        """Only the configured person; never enumerate another person's profile."""
        with self._engine.connect() as conn:
            with conn.begin():
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                PostgresOperationalTimeline(self._engine, self._authority_scope)._scope(conn)
                require_private_owner_binding(conn, scope=self._authority_scope,
                    owner=self._owner, binding=self._binding, now=now)
                people = metadata.tables["eva_core.principals"]
                name = conn.execute(sa.select(people.c.display_name).where(
                    people.c.tenant_id == self._authority_scope.tenant_id,
                    people.c.principal_id == self._owner)).scalar_one()
                return {"display_name": name[:120] if isinstance(name, str) and name else "Jij",
                        "scope": "own_private_memory"}

    def _private_channels(self, turn):
        """Validate the destination before reading any retained channel."""
        alias = None if self._bindings is None else self._bindings.private_bridge_principal(
            principal_id=str(self._owner), principal_binding_id=self._binding)
        return memory_engine().retention_private_channels(self, turn, alias)

    def recent_other_channel(self, turn, *, now, after=None):
        """Read one retained private exchange across the verified owner bridge."""
        channels = self._private_channels(turn)
        if not channels:
            return None
        return self._read(now=now, limit=1, context_conversations=channels, after=after,
                          context_voice=True, exclude_conversation=turn.conversation_id)

    def recent_channel_exchanges(self, turn, *, now, after=None):
        """Revalidate both ingresses and current retention in one bounded day snapshot."""
        channels = self._private_channels(turn)
        if not channels:
            return ()
        return self._read(now=now, limit=2, context_conversations=channels, context_voice=True,
                          exclude_conversation=turn.conversation_id, _recent_private_exchanges=True,
                          _channel_through=turn.occurred_at, after=after)

    def recent_private_exchanges(self, *, now: datetime, limit: int = 3, terms: tuple[str, ...] = (),
                                 through: datetime | None = None):
        """Bound history to delivery time. Authority, erasure and retention always use now."""
        if through is not None and (through.utcoffset() is None or through > now):
            raise ValueError("private day cutoff invalid")
        if type(limit) is not int or not 1 <= limit <= 3:
            raise ValueError("recent private exchange limit is invalid")
        if (not isinstance(terms, tuple) or len(terms) > 24 or
                any(not isinstance(t, str) or not re.fullmatch(r"[a-zà-ÿ]{3,28}", t) for t in terms)):
            raise ValueError("private day terms invalid")
        return self._read(now=now, limit=limit, _recent_private_exchanges=True, _day_terms=terms,
                          _channel_through=through.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if through else None)

    def search_private_history(self, turn, query_text: str, *, now: datetime,
                               limit: int = 3) -> tuple[tuple[ConversationMemoryDocument, str], ...]:
        """Select at most three newest lexical matches across admitted private channels.

        Search is applied in PostgreSQL before the result limit, so older retained
        conversations are eligible. This does not rank semantic relevance or claim
        an exhaustive history; current private owner authority is checked in _read.
        """
        channels = self._private_channels(turn)
        if not channels:
            return ()
        if (not isinstance(query_text, str) or not query_text.strip()
                or len(query_text.encode("utf-8")) > 1024
                or type(limit) is not int or not 1 <= limit <= 3):
            raise ValueError("private history query or result limit is invalid")
        return self._read(now=now, limit=limit, context_conversations=channels,
                          context_voice=True, history_query=query_text)

    def selected_private_sources(
        self, query: RecallCurrentFacts,
        selected_refs: tuple[tuple[str, str, str], ...], *, now: datetime,
        follow_revisions: bool = True,
    ) -> tuple[dict[str, object], ...]:
        """Resolve at most three exact original ingresses selected by semantic recall.

        The canonical verified owner can have server-admitted project conversations.
        A Telegram bridge remains tied to its exact private chat. This method does
        not search history or infer missing source identities from derived text.
        """
        owner = str(self._owner)
        alias = None if self._bindings is None else self._bindings.private_bridge_principal(
            principal_id=owner, principal_binding_id=self._binding)
        refs = memory_engine().retention_references(self, query, selected_refs, owner, alias, False)
        if refs is None:
            return ()
        binding = query.scope.get("observation_binding_sha256")
        selected = (() if not refs else self._read(now=now, limit=3, selected_refs=refs,
            selected_query=query, _follow_learning_revisions=follow_revisions))
        if not follow_revisions or binding is not None:
            return selected
        # Typed learning is already retained in this scoped outbox. It must not
        # depend on Hindsight selecting an extracted or consolidated fact first.
        recent = self._read(now=now, limit=MAX_LEARNING_RECORDS, selected_refs=(),
            selected_query=query, _recent_learning=True)
        seen = {(item["principal_id"], item["source_ref"], item["evidence_ref"]) for item in selected}
        return selected + tuple(item for item in recent if
            (item["principal_id"], item["source_ref"], item["evidence_ref"]) not in seen)

    def require_learning_query(self, query: RecallCurrentFacts, *, now: datetime) -> None:
        """Authorize a current private learning write without inventing a source."""
        owner = str(self._owner)
        alias = None if self._bindings is None else self._bindings.private_bridge_principal(
            principal_id=owner, principal_binding_id=self._binding)
        if memory_engine().retention_references(self, query, (), owner, alias, True) is None:
            raise PeopleMemoryOverviewError("learning private source scope differs")
        # An empty selection still performs the same current owner/bridge checks
        # in the read-only snapshot; it never adopts a nearby memory source.
        self._read(now=now, limit=1, selected_refs=(), selected_query=query)

    def learning_source(self, query: RecallCurrentFacts, source_ref: str,
                        evidence_ref: str, *, now: datetime,
                        follow_revisions: bool = True) -> dict[str, object] | None:
        """Revalidate one exact predecessor through the existing private source route."""
        if not is_human_understanding_reference(evidence_ref):
            return None
        sources = self.selected_private_sources(
            query, ((query.principal_id, source_ref, evidence_ref),), now=now,
            follow_revisions=follow_revisions)
        matching = [item for item in sources if
            (item["principal_id"], item["source_ref"], item["evidence_ref"])
            == (query.principal_id, source_ref, evidence_ref)]
        return None if len(matching) != 1 else matching[0].get("learning_context")

    def _learning_context(self, connection, query: RecallCurrentFacts, *,
                          principal_id: str, source_ref: str, evidence_ref: str,
                          now: datetime, follow_revisions: bool = True,
                          _verified_auth=None, _learning_successor_map=None,
                          _initial_doc=None, _learning_doc_cache=None) -> dict[str, object] | None:
        """Validate the entire bounded chain in the same current authority snapshot."""
        return memory_engine().retention_learning(
            self, connection, query, (principal_id, source_ref, evidence_ref), now,
            follow_revisions, _verified_auth, _learning_successor_map, _initial_doc,
            _learning_doc_cache,
        )

    def _build_learning_successor_map(
        self, connection, query: RecallCurrentFacts, *, owners: list[str], now: datetime
    ) -> dict[tuple[str, str, str], tuple[tuple[str, str], ...] | None]:
        """Batch-load all learning successor edges in 1 query inside the active REPEATABLE READ snapshot."""
        from eva.application.human_understanding import CONTENT_PREFIX
        e, c = operational_events.c, operational_checkpoints.c
        data = e.payload["data"]
        rows = connection.execute(sa.select(e.event_type, e.payload, e.payload_sha256).join(
            operational_checkpoints, sa.and_(c.tenant_id == e.tenant_id,
                c.installation_id == e.installation_id, c.thread_id == e.thread_id)).where(
            e.tenant_id == self._scope.tenant_id, e.installation_id == self._scope.installation_id,
            e.sequence == 1, e.occurred_at <= now,
            e.event_type.in_(("HUMAN_UNDERSTANDING_ADMITTED", "MEMORY_RETAIN_QUEUED")),
            data["principal_id"].astext.in_(owners),
            data["project_id"].astext.is_not_distinct_from(query.project_id),
            sa.or_(
                e.event_type == "HUMAN_UNDERSTANDING_ADMITTED",
                sa.and_(
                    e.event_type == "MEMORY_RETAIN_QUEUED",
                    data["evidence_ref"].astext.startswith("human-understanding:"),
                    data["content"].astext.startswith(CONTENT_PREFIX),
                ),
            ),
        ).execution_options(yield_per=32))
        try:
            return memory_engine().retention_successors(rows)
        finally:
            rows.close()

    def _learning_successors(self, connection, query, *, principal_id, source_ref,
                             evidence_ref, now, _learning_successor_map=None):
        if _learning_successor_map is not None:
            key = (principal_id, source_ref, evidence_ref)
            return _learning_successor_map.get(key, ())
        from eva.application.human_understanding import CONTENT_PREFIX
        from eva.contracts.canonical_json import canonical_json_bytes
        e, c = operational_events.c, operational_checkpoints.c
        data = e.payload["data"]
        timeline = PostgresOperationalTimeline(self._engine, self._scope)
        timeline._scope(connection)
        # Admission metadata carries no model interpretation. The document path
        # also covers pre-existing typed sources without an action-admission row.
        relation = sa.or_(
            sa.and_(e.event_type == "HUMAN_UNDERSTANDING_ADMITTED",
                data["previous_source_ref"].astext == source_ref,
                data["previous_evidence_ref"].astext == evidence_ref),
            sa.and_(e.event_type == "MEMORY_RETAIN_QUEUED",
                data["evidence_ref"].astext.startswith("human-understanding:"),
                data["content"].astext.startswith(CONTENT_PREFIX),
                data["content"].astext.contains('"previous_source_ref":' + canonical_json_bytes(source_ref).decode(), autoescape=True),
                data["content"].astext.contains('"previous_evidence_ref":' + canonical_json_bytes(evidence_ref).decode(), autoescape=True)))
        rows = connection.execute(sa.select(e.thread_id, e.payload, e.payload_sha256).join(
            operational_checkpoints, sa.and_(c.tenant_id == e.tenant_id,
                c.installation_id == e.installation_id, c.thread_id == e.thread_id)).where(
            e.tenant_id == self._scope.tenant_id, e.installation_id == self._scope.installation_id,
            e.sequence == 1, e.occurred_at <= now,
            # Keep the indexed event-type restriction outside the JSON relation.
            # Runtime RLS cannot push its LIKE branches below the security barrier.
            e.event_type.in_(("HUMAN_UNDERSTANDING_ADMITTED", "MEMORY_RETAIN_QUEUED")),
            data["principal_id"].astext == principal_id,
            data["project_id"].astext.is_not_distinct_from(query.project_id), relation,
        ).limit(MAX_LEARNING_RECORDS * 2 + 1)).all()
        if len(rows) > MAX_LEARNING_RECORDS * 2:
            return None
        references = set()
        for row in rows:
            if canonical_sha256(row.payload) != bytes(row.payload_sha256).hex():
                raise PeopleMemoryOverviewError("learning successor hash differs")
            value = row.payload["data"]
            reference = (value.get("source_ref"), value.get("evidence_ref"))
            if not isinstance(reference[0], str) or not is_human_understanding_reference(reference[1]):
                return None
            references.add(reference)
        return tuple(sorted(references))

    def _reference_ids(self, conn, owners, now, edges, ordinary=()):
        """Use a bounded tuple filter for revisions visible in this snapshot."""
        keys = memory_engine().retention_reference_keys(edges)
        if not keys:
            return None
        # Include standalone day proofs in the existing scan. Otherwise a
        # single unrelated compacted source would force a second full scan.
        if ordinary:
            keys = sorted(set(keys).union(ordinary))
            if len(keys) > 256:
                return None
        e = operational_events.c
        data = e.payload["data"]
        refs = {key: [] for key in keys}
        # Never narrow a lookup using incomplete results. A duplicate beyond
        # this bound must still invalidate the full document lookup.
        rows = conn.execute(sa.select(
            e.event_id, data["principal_id"].astext, data["source_ref"].astext,
            data["evidence_ref"].astext,
        ).where(
            e.tenant_id == self._scope.tenant_id, e.installation_id == self._scope.installation_id,
            e.event_type == "MEMORY_RETAIN_QUEUED", e.sequence == 1, e.occurred_at <= now,
            data["principal_id"].astext.in_(owners),
            # A cheap membership test before the exact triple avoids evaluating
            # the full JSON comparison for unrelated memory records.
            data["source_ref"].astext.in_(sorted({source for _, source, _ in keys})),
            sa.tuple_(data["principal_id"].astext, data["source_ref"].astext,
                      data["evidence_ref"].astext).in_(keys),
        ).limit(4097))
        for index, (event_id, principal, source, evidence) in enumerate(rows):
            if index == 4096:
                return None
            refs[(principal, source, evidence)].append(event_id)
        return refs

    @staticmethod
    def _latest_reference_rows(base, keys):
        """Apply the single-reference newest-first order to each exact triple."""
        e = operational_events.c
        data = e.payload["data"]
        columns = (data["principal_id"].astext, data["source_ref"].astext, data["evidence_ref"].astext)
        return base.where(sa.tuple_(*columns).in_(keys)).ext(distinct_on(*columns)).order_by(
            *columns, e.occurred_at.desc(), e.event_id.desc())

    def _compacted_sources(self, conn, base, keys, owners, alias, stamp, reference_ids):
        """Read the same latest per-reference proofs in one authorized snapshot."""
        if reference_ids is not None and all(key in reference_ids for key in keys):
            ids = [eid for key in keys for eid in reference_ids[key]]
            base = base.where(operational_events.c.event_id.in_(ids))
        query = self._latest_reference_rows(base, keys)
        return memory_engine().retention_compacted_sources(
            self, conn.execute(query).all(), owners, alias, stamp)

    def _read(self, *, now: datetime, limit: int, before: str | None = None,
              source_id: str | None = None, context_conversations=None, after=None,
              context_voice=False, exclude_conversation=None, history_query=None,
              selected_refs=None, selected_query: RecallCurrentFacts | None = None,
              _connection=None, _learning_document: bool = False,
              _follow_learning_revisions: bool = True, _recent_learning: bool = False,
              _reference_lookup=None, _day_references=None, _recent_private_exchanges: bool = False,
              _verified_auth=None, _channel_through: str | None = None, _day_terms=()):
        cursor = memory_source_page_request(limit, before)
        if now.tzinfo is None or now.utcoffset() != timedelta(0) or now.microsecond:
            raise ValueError("memory source time must be whole-second UTC")
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        e, c = operational_events.c, operational_checkpoints.c
        data = e.payload["data"]
        audience = data["audience"]
        connection_context = (self._engine.connect().execution_options(isolation_level="REPEATABLE READ")
                              if _connection is None else nullcontext(_connection))
        with connection_context as conn:
            with (conn.begin() if _connection is None else nullcontext()):
                if _connection is None:
                    conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                if _connection is not None and _verified_auth is not None:
                    authority, alias, owners, reference_ids, compacted_sources = _verified_auth
                else:
                    # Local dashboard authority and conversation storage have distinct
                    # namespaces on an existing installation. Never infer one from the other.
                    PostgresOperationalTimeline(self._engine, self._authority_scope)._scope(conn)
                    authority = require_private_owner_binding(
                        conn, scope=self._authority_scope, owner=self._owner,
                        binding=self._binding, now=now,
                    )
                    alias = None if self._bindings is None else self._bindings.private_bridge_principal(
                        principal_id=str(self._owner), principal_binding_id=self._binding
                    )
                    if (authority.provider_id, authority.channel_id) not in {
                        ("telegram", "private"), ("eva-dashboard", "owner-local"),
                    }:
                        raise PeopleMemoryOverviewError("owner bridge provider is not verified")
                    owners = [str(self._owner)] + ([alias] if alias else [])
                    reference_ids = None
                    compacted_sources = {}
                    _verified_auth = (authority, alias, owners, reference_ids, compacted_sources)
                # A scope-only learning check has verified the current owner,
                # channel and bridge. There is no source or ingress to fetch.
                if selected_refs == () and selected_query is not None and not _recent_learning:
                    return ()
                private = sa.or_(
                    sa.and_(audience["kind"].astext == "private_person",
                            audience["principal_id"].astext == data["principal_id"].astext),
                    sa.not_(data.has_key("audience")),
                )
                owned = data["principal_id"].astext == str(self._owner)
                if alias:
                    owned = sa.or_(owned, sa.and_(data["principal_id"].astext == alias,
                                                  data["conversation_id"].astext == alias))
                query = sa.select(e.event_id, e.occurred_at, e.payload, e.payload_sha256,
                                  c.phase).select_from(operational_events.join(
                    operational_checkpoints, sa.and_(e.tenant_id == c.tenant_id,
                        e.installation_id == c.installation_id, e.thread_id == c.thread_id)
                )).where(
                    e.tenant_id == self._scope.tenant_id,
                    e.installation_id == self._scope.installation_id,
                    e.event_type == "MEMORY_RETAIN_QUEUED", e.sequence == 1,
                    e.thread_id.startswith("memory-retain:"),
                    e.occurred_at <= now, owned, private,
                    # Completed retain checkpoints stay completed after redaction.
                    # The erasure receipt, not their old phase, hides the source.
                    sa.not_(data.has_key("content_erasure")),
                    data["tenant_id"].astext == self._tenant,
                    data["installation_id"].astext == self._installation,
                    sa.not_(data["conversation_id"].astext.startswith("telegram:-")),
                    c.phase.in_(("memory_queued", "memory_retaining", "memory_retry",
                                 "memory_retained", "memory_needs_help", "memory_not_selected")),
                    sa.or_(data["retention_until"].astext.is_(None),
                           data["retention_until"].astext > stamp),
                )
                if _recent_private_exchanges or history_query is not None:
                    # Only the canonical owner may use dashboard and voice.
                    # Its verified bridge is always tied to its exact private chat.
                    owner_convs = [
                        data["conversation_id"].astext == f"dashboard:{self._binding}",
                        data["conversation_id"].astext.startswith("voice:"),
                    ]
                    if alias:
                        owner_convs.append(data["conversation_id"].astext == alias)
                    channels = sa.and_(data["principal_id"].astext == str(self._owner), sa.or_(*owner_convs))
                    if alias is not None:
                        channels = sa.or_(channels, sa.and_(
                            data["principal_id"].astext == alias,
                            data["conversation_id"].astext == alias))
                    query = query.where(channels)
                if _recent_private_exchanges:
                    day_ingress = operational_events.alias("recent_private_ingress")
                    original = day_ingress.c.payload["data"]
                    query = query.join(day_ingress, sa.and_(
                        day_ingress.c.tenant_id == e.tenant_id,
                        day_ingress.c.installation_id == e.installation_id,
                        day_ingress.c.thread_id == sa.literal("conversation:") + data["source_ref"].astext,
                        day_ingress.c.sequence == 1,
                        day_ingress.c.event_type == "INGRESS_COMMITTED",
                        day_ingress.c.occurred_at >= now - timedelta(hours=24),
                        day_ingress.c.occurred_at <= now,
                        original["kind"].astext == "conversation_ingress",
                        original["principal_id"].astext == data["principal_id"].astext,
                        original["conversation_id"].astext == data["conversation_id"].astext,
                        original["message_id"].astext == data["source_ref"].astext,
                        original["project_id"].astext.is_(None),
                        sa.not_(original.has_key("content_erasure")),
                        original["text"].astext.is_not(None),
                    )).add_columns(
                        day_ingress.c.payload.label("day_ingress_payload"),
                        day_ingress.c.payload_sha256.label("day_ingress_payload_sha256"),
                    ).where(
                        audience["kind"].astext == "private_person",
                        e.occurred_at >= now - timedelta(hours=24),
                        data["occurred_at"].astext <= min(stamp, _channel_through or stamp),
                        data["project_id"].astext.is_(None),
                        data["trust"].astext == "direct_user",
                        data["retention_mode"].astext == "dream",
                        data["evidence_ref"].astext == sa.literal("conversation-reply:") + data["source_ref"].astext,
                        sa.not_(data.has_key("content_compaction")),
                    )
                    if _day_terms:
                        # Filter the original person's words before limiting. Never match an
                        # assistant reply, recalled text or a separate quoted message.
                        dictionary = sa.literal_column("'simple'::regconfig")
                        query = query.where(sa.func.to_tsvector(dictionary, original["text"].astext)
                            .op("@@")(sa.func.to_tsquery(dictionary, " | ".join(_day_terms))))
                if context_conversations is not None:
                    query = query.where(c.phase != "memory_not_selected",
                        sa.not_(data.has_key("content_compaction")))
                    channel_scope = data["conversation_id"].astext.in_(context_conversations)
                    if context_voice:
                        # Only the already verified owner and private audience above
                        # can contribute speech context. A household device cannot.
                        channel_scope = sa.or_(channel_scope, sa.and_(
                            data["principal_id"].astext == str(self._owner),
                            data["conversation_id"].astext.startswith("voice:")))
                    query = query.where(channel_scope, data["project_id"].astext.is_(None))
                    if exclude_conversation is not None:
                        query = query.where(data["conversation_id"].astext != exclude_conversation)
                    if after is not None:
                        query = query.where(e.occurred_at > after)
                if history_query is not None:
                    dictionary = sa.literal_column("'dutch'::regconfig")
                    # Bound source exchanges before LIMIT. A delayed projection
                    # must not move a conversation into the next local day.
                    words, bounds = private_history_window(history_query)
                    for key, stamp_utc in bounds.items():
                        occurred = data["occurred_at"].astext
                        query = query.where(occurred >= stamp_utc if key == "since" else occurred < stamp_utc)
                    terms = sa.func.plainto_tsquery(dictionary, words)
                    reply = operational_events.alias("private_history_reply")
                    reply_data = reply.c.payload["data"]
                    # Search only the exact reply paired with this still-retained
                    # private source. Presentation revalidates the journal reply.
                    reply_match = sa.exists(sa.select(1).select_from(reply).where(
                        reply.c.tenant_id == e.tenant_id,
                        reply.c.installation_id == e.installation_id,
                        reply.c.thread_id == sa.literal("conversation:") + data["source_ref"].astext,
                        reply.c.event_type == "REPLY_COMMITTED",
                        reply.c.occurred_at <= now,
                        reply_data["kind"].astext == "conversation_reply",
                        reply_data["principal_id"].astext == data["principal_id"].astext,
                        reply_data["conversation_id"].astext == data["conversation_id"].astext,
                        reply_data["message_id"].astext == data["source_ref"].astext,
                        reply_data["project_id"].astext.is_not_distinct_from(data["project_id"].astext),
                        sa.not_(reply_data.has_key("content_erasure")),
                        sa.func.to_tsvector(dictionary,
                            sa.func.coalesce(data["content"].astext, "") + sa.literal(" ")
                            + sa.func.coalesce(reply_data["text"].astext, "")).op("@@")(terms),
                    ).correlate(operational_events))
                    query = query.where(sa.or_(
                        sa.func.to_tsvector(dictionary, sa.func.coalesce(data["content"].astext, "")).op("@@")(terms),
                        reply_match))
                ordinary_query = query
                ingress = None
                if selected_refs is not None:
                    assert selected_query is not None
                    ingress = operational_events.alias("selected_private_ingress")
                    original = ingress.c.payload["data"]
                    binding = selected_query.scope.get("observation_binding_sha256")
                    query = query.join(ingress, sa.and_(
                        ingress.c.tenant_id == e.tenant_id,
                        ingress.c.installation_id == e.installation_id,
                        ingress.c.thread_id == sa.literal("conversation:") + data["source_ref"].astext,
                        ingress.c.sequence == 1, ingress.c.event_type == "INGRESS_COMMITTED",
                        ingress.c.occurred_at <= now,
                        original["kind"].astext == "conversation_ingress",
                        original["principal_id"].astext == data["principal_id"].astext,
                        original["conversation_id"].astext == data["conversation_id"].astext,
                        original["message_id"].astext == data["source_ref"].astext,
                        original["project_id"].astext.is_not_distinct_from(selected_query.project_id),
                        sa.not_(original.has_key("content_erasure")),
                        sa.or_(original["text"].astext.is_not(None),
                            sa.and_(data["evidence_ref"].astext.startswith("human-understanding:"),
                                original.has_key("content_compaction")),
                            sa.and_(data.has_key("content_compaction"),
                                original["content_compaction"] == data["content_compaction"])),
                    )).add_columns(
                        ingress.c.payload.label("ingress_payload"),
                        ingress.c.payload_sha256.label("ingress_payload_sha256"),
                        ingress.c.occurred_at.label("ingress_occurred_at"),
                    ).where(
                        (sa.true() if _recent_learning else sa.tuple_(data["principal_id"].astext,
                            data["source_ref"].astext, data["evidence_ref"].astext).in_(selected_refs)),
                        data["project_id"].astext.is_not_distinct_from(selected_query.project_id),
                        data["privacy_class"].astext.in_(selected_query.allowed_privacy_classes),
                        data["occurred_at"].astext <= stamp,
                        sa.not_(data["conversation_id"].astext.startswith("household:")),
                    )
                    if binding is not None:
                        query = query.where(
                            data["evidence_ref"].astext == f"observation-binding:{binding}",
                            original["observation_binding"]["binding_sha256"].astext == binding,
                        )
                    else:
                        query = query.where(sa.not_(data["evidence_ref"].astext.startswith("observation-binding:")))
                    # Several selected facts can share one original ingress. Choose
                    # one still-admitted source proof per ingress, never a nearby turn.
                    if _recent_learning:
                        from eva.application.human_understanding import CONTENT_PREFIX
                        query = query.where(c.phase == "memory_retained", c.status == "completed",
                            data["trust"].astext == "model_inference_unconfirmed",
                            data["evidence_ref"].astext.startswith("human-understanding:"),
                            data["content"].astext.startswith(CONTENT_PREFIX)).order_by(
                                e.occurred_at.desc(), e.event_id.desc())
                    elif _learning_document:
                        query = query.where(c.phase == "memory_retained", c.status == "completed").order_by(
                            e.occurred_at.desc(), e.event_id.desc())
                    else:
                        query = query.ext(distinct_on(ingress.c.event_id)).order_by(
                            ingress.c.event_id, e.occurred_at.desc(), e.event_id.desc())
                if (_learning_document and selected_refs is not None and reference_ids is not None
                        and all(ref in reference_ids for ref in selected_refs)):
                    query = query.where(e.event_id.in_(
                        [eid for ref in selected_refs for eid in reference_ids[ref]]))
                if _reference_lookup is not None:
                    query = query.where(data["principal_id"].astext == _reference_lookup[0],
                        data["source_ref"].astext == _reference_lookup[1],
                        data["evidence_ref"].astext == _reference_lookup[2])
                if source_id is not None:
                    query = query.where(e.event_id == UUID(source_id))
                if cursor:
                    query = query.where(sa.tuple_(e.occurred_at, e.event_id) < cursor)
                if _connection is None or _verified_auth is None:
                    PostgresOperationalTimeline(self._engine, self._scope)._scope(conn)
                if _recent_learning:
                    from eva.application.human_understanding import CONTENT_PREFIX

                    candidates = conn.execute(
                        sa.select(e.event_id, data["source_ref"].astext)
                        .select_from(
                            operational_events.join(
                                operational_checkpoints,
                                sa.and_(
                                    e.tenant_id == c.tenant_id,
                                    e.installation_id == c.installation_id,
                                    e.thread_id == c.thread_id,
                                ),
                            )
                        )
                        .where(
                            e.tenant_id == self._scope.tenant_id,
                            e.installation_id == self._scope.installation_id,
                            e.event_type == "MEMORY_RETAIN_QUEUED",
                            e.sequence == 1,
                            e.thread_id.startswith("memory-retain:"),
                            e.occurred_at <= now,
                            c.phase == "memory_retained",
                            c.status == "completed",
                            data["trust"].astext == "model_inference_unconfirmed",
                            data["evidence_ref"].astext.startswith("human-understanding:"),
                            data["content"].astext.startswith(CONTENT_PREFIX),
                        )
                        .order_by(e.occurred_at.desc(), e.event_id.desc())
                        .limit(MAX_LEARNING_RECORDS * 3 + 4)
                    ).all()
                    if not candidates:
                        return ()
                    assert ingress is not None
                    # The exact ingress join remains authoritative. Supplying
                    # its bounded thread keys avoids scanning every conversation.
                    query = query.where(
                        e.event_id.in_([event_id for event_id, _ in candidates]),
                        ingress.c.thread_id.in_([
                            "conversation:" + source for _, source in candidates if source is not None
                        ]),
                    )
                if _day_references is not None:
                    query = self._latest_reference_rows(query, _day_references)
                elif selected_refs is None:
                    query = query.order_by(e.occurred_at.desc(), e.event_id.desc())
                # Only pagination and duplicate detection need a look-ahead row.
                paged = (not _recent_private_exchanges and selected_refs is None and source_id is None
                         and context_conversations is None and _reference_lookup is None and history_query is None)
                count = limit + int(_learning_document or paged)
                rows = conn.execute(query.limit(count)).all()
                if _learning_document and len(rows) != 1:
                    return None
                sources = []
                native = memory_engine()
                checked = [(row, *native.retention_source_row(
                    self, row, owners, alias, stamp, _recent_private_exchanges, bool(_day_terms),
                    selected_query, selected_refs, _recent_learning,
                )) for row in rows[:limit]]
                # Limit lookups to actual compacted ingresses. Both positive and
                # negative results are valid only inside this REPEATABLE READ.
                needed = {(doc.principal_id, doc.source_ref, "conversation-reply:" + doc.source_ref)
                          for _, doc, _, original in checked
                          if isinstance(original, dict) and "content_compaction" in original
                          and is_human_understanding_reference(doc.evidence_ref)}
                missing = needed.difference(compacted_sources)
                learning_successor_map = None
                learning_doc_cache = None
                if _recent_learning and rows and selected_query is not None:
                    learning_successor_map = self._build_learning_successor_map(
                        conn, selected_query, owners=owners, now=now
                    )
                    learning_doc_cache = {}
                    if len(rows) > 1 and learning_successor_map:
                        reference_ids = self._reference_ids(conn, owners, now, learning_successor_map, missing)
                        _verified_auth = (authority, alias, owners, reference_ids, compacted_sources)
                if missing:
                    compacted_sources.update(dict.fromkeys(missing))
                    compacted_sources.update(self._compacted_sources(
                        conn, ordinary_query, sorted(missing), owners, alias, stamp, reference_ids))
                for row, doc, state, original in checked:
                    if _recent_private_exchanges:
                        if _reference_lookup is not None:
                            return str(row.event_id), doc, state
                        sources.append((doc, state))
                        continue
                    if selected_refs is not None:
                        assert selected_query is not None
                        typed = is_human_understanding_reference(doc.evidence_ref)
                        ordinary = None
                        if typed and isinstance(original, dict) and "content_compaction" in original:
                            # The ordinary exchange and learning record share an ingress.
                            # Revalidate its still-authorized compacted source, not a
                            # model-supplied hash or a copy of expired day text.
                            ordinary = compacted_sources[(doc.principal_id, doc.source_ref,
                                "conversation-reply:" + doc.source_ref)]
                            if ordinary is None:
                                if _learning_document:
                                    return None
                                continue
                        source, initial = native.retention_source_excerpt(
                            doc, original, ordinary, binding, row.ingress_occurred_at, now,
                            _learning_document, _recent_learning, typed,
                        )
                        if _learning_document:
                            return initial
                        if initial is not None:
                            context = self._learning_context(conn, selected_query,
                                principal_id=doc.principal_id, source_ref=doc.source_ref,
                                evidence_ref=doc.evidence_ref, now=now,
                                follow_revisions=_follow_learning_revisions,
                                _verified_auth=_verified_auth,
                                _learning_successor_map=learning_successor_map,
                                _initial_doc=initial,
                                _learning_doc_cache=learning_doc_cache)
                            if context is not None:
                                source["learning_context"] = context
                            elif _recent_learning:
                                continue
                        sources.append(source)
                        continue
                    if _reference_lookup is not None:
                        return str(row.event_id), doc, state
                    if history_query is not None:
                        sources.append((doc, state))
                        continue
                    if source_id is not None or context_conversations is not None:
                        return doc, state
                    compacted = isinstance(doc, CompactedPrivateMemorySource)
                    sources.append(MemorySource(str(row.event_id),
                        row.occurred_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        ("Dagtekst vervallen na droomverwerking; herkomst blijft bewaard."
                         if compacted else doc.content[:2048]),
                        not compacted and len(doc.content) > 2048,
                        state, "compacted" if compacted else "available"))
                if _recent_learning:
                    return tuple(sources)
                if selected_refs is not None:
                    order = {key: index for index, key in enumerate(dict.fromkeys(
                        (ref[0], ref[1]) for ref in selected_refs))}
                    return tuple(sorted(sources, key=lambda item: order[(item["principal_id"], item["source_ref"])]))
                if _recent_private_exchanges and _reference_lookup is not None:
                    return None
                if history_query is not None or _recent_private_exchanges:
                    return tuple(sources)
                if source_id is not None or context_conversations is not None or _reference_lookup is not None:
                    return None
                next_cursor = None
                if len(rows) > limit:
                    last = sources[-1]
                    next_cursor = f"{last.occurred_at}|{last.source_id}"
                return MemorySourcePage(tuple(sources), next_cursor)


_MAX_THREADS_PER_TRACK = 256
_EXPIRY_WARNING = timedelta(hours=24)



@dataclass(frozen=True, slots=True)
class _ErasedMemoryStatusSource:
    """Identity for status validation only; deleted text is never reconstructed."""

    tenant_id: str
    installation_id: str
    document_id: str
    retention_mode: str
    principal_id: str
    audience: MemoryAudience


def _memory_status_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise PeopleMemoryOverviewError("memory status timestamp is malformed")
    try:
        result = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as error:
        raise PeopleMemoryOverviewError("memory status timestamp is malformed") from error
    if result.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise PeopleMemoryOverviewError("memory status timestamp is not canonical")
    return result


def _erased_memory_status_source(data: dict):
    """Validate the existing authorized erasure receipt, without inventing content.

    The original content hash cannot be recalculated after deliberate erasure.
    Preserved historical receipts remain structurally and identity checked.
    """
    try:
        proof, _, _ = memory_engine().memory_source_erasure(data)
    except RuntimeError as error:
        raise PeopleMemoryOverviewError(str(error)) from error
    # The status projection additionally requires canonical UTC spellings.
    occurred = _memory_status_timestamp(data["occurred_at"])
    _memory_status_timestamp(proof["erased_at"])
    if "content_compaction" in data:
        # The compaction identity hash predates the later erasure marker.
        return compacted_private_memory_source_from_data({key: value for key, value in data.items()
                                                         if key != "content_erasure"})
    if "audience" in data:
        audience = memory_audience_from_wire(data["audience"])
    elif data["conversation_id"].startswith("telegram:-"):
        raise PeopleMemoryOverviewError("erased group memory lacks its original audience")
    else:
        audience = MemoryAudience.private_person(principal_id=data["principal_id"])
    mode = data.get("retention_mode", "immediate")
    if not isinstance(mode, str):
        raise PeopleMemoryOverviewError("erased memory source scope is invalid")
    try:
        memory_engine().memory_source_scope(data, audience, mode, occurred)
    except RuntimeError as error:
        raise PeopleMemoryOverviewError(str(error)) from error
    if data.get("retention_until") is not None:
        _memory_status_timestamp(data["retention_until"])
    return _ErasedMemoryStatusSource(data["tenant_id"], data["installation_id"], data["document_id"], mode,
                                     data["principal_id"], audience)


class PostgresPeopleMemoryOverview:
    """Read only the durable status cursors and discard every identifying value."""

    def __init__(self, engine: Engine, *, tenant_id: str, installation_id: str) -> None:
        if not tenant_id.strip() or not installation_id.strip():
            raise ValueError("people and memory overview scope is required")
        self._tenant_id = tenant_id
        self._installation_id = installation_id
        self._timeline = PostgresOperationalTimeline(engine, TimelineScope.for_installation(tenant_id, installation_id))

    def snapshot(
        self, *, now: datetime, hindsight_state: HindsightState
    ) -> PeopleMemoryOverview:
        if now.tzinfo is None or now.utcoffset() != UTC.utcoffset(now):
            raise ValueError("people and memory snapshot time must be UTC")
        if now.microsecond:
            raise ValueError("people and memory snapshot time must use whole seconds")
        memory_flow, memory_diagnostic = self._memory_flow_status()
        return PeopleMemoryOverview(
            memory_diagnostic=memory_diagnostic,
            dynamic_account=self._safe_dynamic_account(),
            group_sharing=self._safe_group_sharing(now),
            memory_flow=memory_flow,
            hindsight=hindsight_state,
        )

    def _validated_threads(
        self, prefix: str
    ) -> Iterator[tuple[CheckpointState, tuple[TimelineEvent, ...]]]:
        # One consistent snapshot for the track instead of a load and events
        # query for every account. iter_threads verifies the checkpoint chain.
        for count, (state, events) in enumerate(
            self._timeline.iter_threads(thread_prefix=prefix, page_size=32), 1
        ):
            if count >= _MAX_THREADS_PER_TRACK:
                raise PeopleMemoryOverviewError(
                    "people and memory overview track exceeded its closed bound"
                )
            if not events or len(events) != state.revision:
                raise PeopleMemoryOverviewError("people and memory timeline differs from its checkpoint")
            for index, event in enumerate(events):
                if event.sequence != index + 1:
                    raise PeopleMemoryOverviewError("people and memory timeline differs from its checkpoint")
                if index and event.occurred_at < events[index - 1].occurred_at:
                    raise PeopleMemoryOverviewError("people and memory timeline time moved backwards")
                self._event_data(event)
            yield state, events

    @staticmethod
    def _event_data(event: TimelineEvent) -> dict[str, object]:
        return memory_event_parts(event, PeopleMemoryOverviewError, "people and memory")[1]

    @staticmethod
    def _require_event_state(
        event: TimelineEvent,
        *,
        phase: str,
        status: str,
        retry_count: int,
        last_error_fingerprint: str | None = None,
    ) -> None:
        checkpoint = event.payload["checkpoint"]
        if not isinstance(checkpoint, dict) or (
            checkpoint.get("phase") != phase
            or checkpoint.get("status") != status
            or checkpoint.get("retry_count") != retry_count
            or checkpoint.get("last_error_fingerprint")
            != last_error_fingerprint
        ):
            raise PeopleMemoryOverviewError(
                "people and memory event state is malformed"
            )

    def _safe_dynamic_account(self) -> DynamicAccountState:
        try:
            return memory_engine().retention_dynamic(
                self._validated_threads("telegram-dynamic-binding:")
            )
        except Exception:
            return "unavailable"

    def _safe_group_sharing(self, now: datetime) -> GroupSharingState:
        try:
            return memory_engine().retention_sharing(
                self, self._validated_threads("telegram-group-consent:"), now
            )
        except Exception:
            return "unavailable"

    def _safe_memory_flow(self) -> MemoryFlowState:
        return self._memory_flow_status()[0]

    def _memory_retain_storage_digest(self) -> tuple[object, ...] | None:
        timeline = getattr(self, "_timeline", None)
        engine = getattr(timeline, "_engine", None)
        scope_val = getattr(timeline, "_scope_value", None)
        if (
            not isinstance(timeline, PostgresOperationalTimeline)
            or engine is None
            or scope_val is None
            or "iter_threads" in timeline.__dict__
            or "_validate_memory_timeline" in self.__dict__
        ):
            return None
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                timeline._scope(connection)
                row = connection.execute(
                    sa.text(
                        """
                        SELECT
                          (SELECT count(*)::text || ':' || coalesce(bit_xor(hashtextextended(
                              thread_id || ':' || checkpoint_id || ':' || coalesce(operation_id, '') || ':'
                              || phase || ':' || status || ':' || retry_count::text || ':'
                              || coalesce(encode(last_error_fingerprint, 'hex'), '') || ':'
                              || revision::text || ':' || xmin::text, 0)), 0)::text
                           FROM eva_core.operational_checkpoints
                           WHERE tenant_id = :tenant_id
                             AND installation_id = :installation_id
                             AND thread_id >= 'memory-retain:'
                             AND thread_id < 'memory-retain;'),
                          (SELECT count(*)::text || ':' || coalesce(bit_xor(hashtextextended(
                              event_id::text || ':' || thread_id || ':' || sequence::text || ':'
                              || checkpoint_id || ':' || coalesce(operation_id, '') || ':'
                              || event_type || ':' || encode(payload_sha256, 'hex') || ':' || xmin::text, 0)), 0)::text
                           FROM eva_core.operational_events
                           WHERE tenant_id = :tenant_id
                             AND installation_id = :installation_id
                             AND thread_id >= 'memory-retain:'
                             AND thread_id < 'memory-retain;')
                        """
                    ),
                    {
                        "tenant_id": scope_val.tenant_id,
                        "installation_id": scope_val.installation_id,
                    },
                ).one()
                return (str(row[0]), str(row[1]), id(canonical_sha256))
            finally:
                transaction.rollback()

    def _memory_flow_status(self) -> tuple[MemoryFlowState, MemoryFlowDiagnostic | None]:
        try:
            if self._timeline.list_checkpoints(thread_prefix="memory-dream:",
                    statuses=("needs_help",), limit=1):
                return "needs_help", None
            storage_digest = self._memory_retain_storage_digest()
            if (
                storage_digest is not None
                and self.__dict__.get("_last_memory_flow_digest") == storage_digest
                and "_last_memory_flow_result" in self.__dict__
            ):
                return self.__dict__["_last_memory_flow_result"]
            threads = self._timeline.iter_threads(thread_prefix="memory-retain:")
            observed: set[MemoryFlowState] = set()
            # Retain only the newest proof for each thread. A large archive must
            # never create an unbounded cache during the first overview scan.
            cache: dict[str, tuple[object, MemoryFlowState]] = self.__dict__.setdefault(
                "_validated_retain_cache", {}
            )
            for state, events in threads:
                cached = cache.get(state.thread_id)
                cache_key = None
                if len(events) <= 32 and (cached is not None or len(cache) < 8192):
                    cache_key = (state, tuple(
                        (item.event_id, item.sequence, item.checkpoint_id, item.operation_id,
                         item.event_type, item.payload_sha256, item.occurred_at)
                        for item in events
                    ))
                    if cached is not None and cached[0] == cache_key:
                        observed.add(cached[1])
                        continue
                try:
                    flow = self._validate_memory_timeline(state, events)
                except PeopleMemoryOverviewError as error:
                    isolated = self._isolated_historical_chronology(state, events)
                    if isolated is None:
                        if self._bound_reconciled_history(state, events):
                            return "unavailable", "historical_reconciled_attention"
                        if str(error) in {
                            "memory retention attempt is out of order",
                            "memory retention success is out of order",
                            "memory retention terminal state is out of order",
                            "erased memory source is not terminal",
                        }:
                            return "unavailable", "historical_protocol_attention"
                        raise
                    flow = isolated
                if cache_key is not None:
                    cache[state.thread_id] = (cache_key, flow)
                observed.add(flow)
            priorities: tuple[MemoryFlowState, ...] = (
                "needs_help",
                "retrying",
                "processing",
                "up_to_date",
            )
            primary: MemoryFlowState = "no_signals"
            for priority in priorities:
                if priority in observed:
                    primary = priority
                    break
            result = (primary, None)
            if storage_digest is not None:
                self.__dict__["_last_memory_flow_digest"] = storage_digest
                self.__dict__["_last_memory_flow_result"] = result
            return result
        except OperationalTimelineError as error:
            if str(error) == "timeline time moved backwards":
                return "unavailable", "historical_timeline_attention"
            return "unavailable", None
        except Exception:
            return "unavailable", None

    def _validate_closed_reconciliation(self, document, source_hash, events) -> None:
        memory_engine().retention_closed(self, document, source_hash, events)

    def _isolated_historical_chronology(
        self, state: CheckpointState, events: tuple[TimelineEvent, ...]
    ) -> MemoryFlowState | None:
        """Only an explicitly isolated and verified history can restore status."""
        try:
            return memory_engine().retention_isolated(self, state, events)
        except Exception:
            return None

    def _bound_reconciled_history(self, state, events) -> bool:
        """Diagnose a bound legacy result without accepting its invalid history."""
        if len(events) < 2 or events[-1].event_type != "MEMORY_RETAIN_RESULT_RECONCILED":
            return False
        try:
            for event in events:
                self._event_data(event)
            document = conversation_memory_document_from_outbox_data(self._event_data(events[0]))
            digest = (document.content_compaction.content_sha256 if isinstance(document, CompactedPrivateMemorySource)
                      else hashlib.sha256(document.content.encode()).hexdigest())
            operation_id = str(uuid5(NAMESPACE_URL, document.document_id))
            if (events[0].event_type != "MEMORY_RETAIN_QUEUED"
                    or document.tenant_id != self._tenant_id or document.installation_id != self._installation_id
                    or state.thread_id != PostgresMemoryOutbox._thread_id(document.document_id)
                    or any(event.operation_id != operation_id for event in events)):
                return False
            self._validate_closed_reconciliation(document, digest, events)
            return True
        except Exception:
            return False

    def _validate_memory_timeline(
        self, state: CheckpointState, events: tuple[TimelineEvent, ...]
    ) -> MemoryFlowState:
        first = events[0]
        queued_data = self._event_data(first)
        erasure = queued_data.get("content_erasure")
        if erasure is not None and not isinstance(erasure, dict):
            raise PeopleMemoryOverviewError("erased memory source proof differs")
        document = (_erased_memory_status_source(queued_data) if erasure is not None
                    else conversation_memory_document_from_outbox_data(queued_data))
        source_content_sha256 = (None if isinstance(document, _ErasedMemoryStatusSource) else
            document.content_compaction.content_sha256
            if isinstance(document, CompactedPrivateMemorySource)
            else hashlib.sha256(document.content.encode()).hexdigest())
        source_payload_sha256 = (None if isinstance(document, _ErasedMemoryStatusSource) else
            document.content_compaction.source_payload_sha256
            if isinstance(document, CompactedPrivateMemorySource) else canonical_sha256(queued_data))
        operation_id = str(uuid5(NAMESPACE_URL, document.document_id))
        if (
            first.event_type != "MEMORY_RETAIN_QUEUED"
            or document.tenant_id != self._tenant_id
            or document.installation_id != self._installation_id
            or state.thread_id
            != f"memory-retain:{hashlib.sha256(document.document_id.encode()).hexdigest()}"
            or any(event.operation_id != operation_id for event in events)
        ):
            raise PeopleMemoryOverviewError("memory retention admission is malformed")
        self._require_event_state(
            first, phase="memory_queued", status="active", retry_count=0
        )

        # Reuse the outbox proof validator. Unlike the repair tool, the live
        # overview may never accept an ordering defect as evidence of success.
        has_closed = any(event.event_type == "MEMORY_RETAIN_RESULT_RECONCILED" for event in events)
        records = memory_retain_records(events, queued_data) if has_closed else []
        erased_at = _memory_status_timestamp(erasure["erased_at"]) if erasure is not None else None
        try:
            proof = memory_engine().memory_prefix(
                self._timeline, events, first.payload["checkpoint"], records,
                document.document_id, document.principal_id, document.audience, document.retention_mode,
                source_content_sha256, source_payload_sha256, erased_at, erasure,
                status_view=True,
            )
        except RuntimeError as error:
            raise PeopleMemoryOverviewError(str(error)) from error
        if proof["defect_code"] is not None:
            detail = {
                "attempt_out_of_order": "memory retention attempt is out of order",
                "success_out_of_order": "memory retention success is out of order",
                "terminal_state_out_of_order": "memory retention terminal state is out of order",
                "erased_not_terminal": "erased memory source is not terminal",
            }.get(proof["defect_code"], "people and memory timeline time moved backwards")
            raise PeopleMemoryOverviewError(detail)
        if erasure is not None:
            if state.status != "completed":
                raise PeopleMemoryOverviewError("erased memory source is not terminal")
            if has_closed and isinstance(document, CompactedPrivateMemorySource):
                # The original queue hash is still verifiable for a compacted source.
                for index, event in enumerate(events):
                    if event.event_type == "MEMORY_RETAIN_RESULT_RECONCILED":
                        self._validate_closed_reconciliation(document, source_content_sha256, events[:index + 1])
            return "no_signals"
        if proof["terminal_disposition"] in {"retained", "not_selected"}:
            return "up_to_date"
        if proof["terminal_disposition"] == "needs_help":
            return "needs_help"
        return "retrying" if events[-1].event_type == "MEMORY_RETAIN_RETRY_SCHEDULED" else "processing"

    @staticmethod
    def _parse_timestamp(value: object) -> datetime:
        if not isinstance(value, str):
            raise PeopleMemoryOverviewError("group consent expiry is malformed")
        try:
            parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=UTC
            )
        except ValueError as error:
            raise PeopleMemoryOverviewError(
                "group consent expiry is malformed"
            ) from error
        return parsed


__all__ = ["PostgresPeopleMemoryOverview"]

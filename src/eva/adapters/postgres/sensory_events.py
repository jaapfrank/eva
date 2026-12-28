"""Append-only persistence for normalized connector sensory events."""

from __future__ import annotations

from dataclasses import asdict
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import hashlib
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    CheckpointState,
    PostgresOperationalTimeline,
    TimelineEvent,
    TimelineScope,
    insert_initial_timeline_thread,
    operational_checkpoints,
    operational_events,
    transition_timeline_thread,
)
from eva.application import task_runtime
from eva.application.sensory import SensoryEvent
from eva.application.free_will import (
    AutonomousAdmissionBlocker,
    AutonomousUsageUncertain,
    FreeWillDecision,
    ProactiveExpressionClaim,
    SensoryDecisionClaim,
    passive_sensory_state_key,
)
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256


# Historical admission failures, not a general provider-error retry policy.
_LEGACY_COST_BLOCK_FINGERPRINT = hashlib.sha256(
    b"ConversationModelError: autonomous model spend has no verified price"
).hexdigest()


def _household_observation_selection_key(event: SensoryEvent) -> tuple:
    """Keep the newest camera outcome independently from ordinary sensor state.

    Failed or empty newer camera evidence supersedes an older positive image.
    A later binary reset must not erase that newer camera outcome either.
    The original trigger, retrieval time and unknown capture time remain intact;
    selecting an image does not turn it into a live presence assertion.
    """
    camera = event.payload.get('camera_observation')
    if isinstance(camera, dict) and camera.get('device_id'):
        return event.source, 'camera_evidence', camera.get('device_id')
    return event.source, 'sensor_state', event.payload.get('entity_id')


def _select_household_observation_members(events, household_binding, *, truncated_at=None):
    """Select existing newest-first sources without hiding conflicting camera evidence.

    Resolve ambiguity before the member/byte cut. The last timestamp of a full
    SQL page cannot prove that a same-second sibling is absent beyond that page.
    """
    newest = {}
    for event in events:
        key = _household_observation_selection_key(event)
        if key[1] != 'camera_evidence':
            continue
        identity = canonical_sha256(
            household_binding.observation_event(event).payload['observation'])
        previous = newest.get(key)
        if previous is None or event.occurred_at > previous[0]:
            newest[key] = (event.occurred_at, identity, False)
        elif event.occurred_at == previous[0] and identity != previous[1]:
            newest[key] = (previous[0], previous[1], True)
    ambiguous = {key for key, (at, _, conflict) in newest.items()
                 if conflict or (truncated_at is not None and at <= truncated_at)}
    selected, members, keys = [], [], set()
    for event in events:
        key = _household_observation_selection_key(event)
        if key in ambiguous or key in keys:
            continue
        public = household_binding.observation_event(event).payload['observation']
        # Preserve the existing single-source path's own normalization bounds.
        if len(events) > 1 and (len(members) >= 16
                or len(canonical_json_bytes([*members, public])) > 6144):
            break
        keys.add(key)
        members.append(public)
        selected.append(event)
    return selected, members, keys


class PostgresSensoryEventStore:
    def __init__(
        self,
        engine: sa.Engine,
        *,
        tenant_id: str,
        installation_id: str,
        decision_lease_seconds: int = 60,
        observation_freshness_seconds: int = 300,
        recovery_started_at: datetime | None = None,
        historical_group_size: int = 1,
        initiative_principal_id: str | None = None,
        initiative_authorizer=None,
        context_reviews_only: bool = False,
        private_followups_only: bool = False,
        private_exchange_reader=None,
        private_family_reader=None,
        household_binding=None,
        private_work_context_reader=None,
        private_review_profile: str | None = None,
        private_capability_context_reader=None,
        attention_source_resolver=None,
        initiative_failure_context_reader=None,
        deduplicate_silence_seconds: int = 3600,
        max_historical_batch_age_seconds: int | None = None,
    ) -> None:
        self._timeline = PostgresOperationalTimeline(
            engine,
            TimelineScope(
                tenant_id=uuid5(NAMESPACE_URL, f"eva2:{tenant_id}"),
                installation_id=uuid5(
                    NAMESPACE_URL, f"eva2:{tenant_id}:{installation_id}"
                ),
            ),
        )
        if not 10 <= decision_lease_seconds <= 300:
            raise ValueError("sensory decision lease is outside 10..300 seconds")
        self._decision_lease_seconds = decision_lease_seconds
        if isinstance(observation_freshness_seconds, bool) or not isinstance(
            observation_freshness_seconds, int
        ) or observation_freshness_seconds < 1:
            raise ValueError("observation freshness must be positive seconds")
        if recovery_started_at is not None and recovery_started_at.tzinfo is None:
            raise ValueError("recovery timestamp must be timezone-aware")
        self._observation_freshness = timedelta(seconds=observation_freshness_seconds)
        self._recovery_started_at = recovery_started_at
        if isinstance(deduplicate_silence_seconds, bool) or not isinstance(deduplicate_silence_seconds, int) or deduplicate_silence_seconds < 0:
            raise ValueError("deduplicate silence window must be non-negative seconds")
        self._deduplicate_silence = timedelta(seconds=deduplicate_silence_seconds)
        if max_historical_batch_age_seconds is not None and (
            isinstance(max_historical_batch_age_seconds, bool)
            or not isinstance(max_historical_batch_age_seconds, int)
            or max_historical_batch_age_seconds < 60
        ):
            raise ValueError("max historical batch age must be at least 60 seconds")
        self._max_historical_batch_age = (
            None if max_historical_batch_age_seconds is None else timedelta(seconds=max_historical_batch_age_seconds)
        )
        self._recent_sensory_silences: dict[str, tuple[str, datetime]] = {}
        if (isinstance(historical_group_size, bool)
                or not isinstance(historical_group_size, int)
                or not 1 <= historical_group_size <= 16):
            raise ValueError("historical group size is outside 1..16")
        self._historical_group_size = historical_group_size
        self._initiative_principal_id = initiative_principal_id
        self._initiative_authorizer = initiative_authorizer
        if context_reviews_only and (initiative_principal_id is None or initiative_authorizer is None):
            raise ValueError("private context reviews require the current owner mandate")
        if private_followups_only and (not context_reviews_only or household_binding is not None):
            raise ValueError("private follow-ups require the private owner review store")
        if private_exchange_reader is not None and not private_followups_only:
            raise ValueError("private exchanges require the private follow-up store")
        if private_family_reader is not None and not private_followups_only:
            raise ValueError("family moments require private contact authority")
        self._family_reader = private_family_reader
        self._private_exchange_reader = private_exchange_reader
        self.private_followups_only = private_followups_only
        self.private_check_outcome: str | None = None
        self._draft_unavailable = False
        self._household_binding = household_binding
        self._household_interval = self._observation_freshness
        if household_binding is not None:
            from eva.application.household_initiative import HouseholdInitiativeBinding
            if (not isinstance(household_binding, HouseholdInitiativeBinding)
                    or not context_reviews_only
                    or household_binding.tenant_id != tenant_id
                    or household_binding.installation_id != installation_id):
                raise ValueError("household initiative storage binding differs")
        if private_work_context_reader is not None and (
                not callable(private_work_context_reader) or not context_reviews_only
                or household_binding is not None):
            raise ValueError("private work context requires the private owner review store")
        if private_review_profile is not None and (not context_reviews_only
                or household_binding is not None or not isinstance(private_review_profile, str)
                or not 0 < len(private_review_profile) <= 80
                or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in private_review_profile)):
            raise ValueError("private review profile requires its private owner store")
        if private_capability_context_reader is not None and (
                not callable(private_capability_context_reader) or not context_reviews_only
                or household_binding is not None):
            raise ValueError("private capability context requires the private owner review store")
        if attention_source_resolver is not None and (not callable(attention_source_resolver)
                or not context_reviews_only or household_binding is not None):
            raise ValueError("source attention requires the private owner review store")
        if initiative_failure_context_reader is not None and (
                not callable(initiative_failure_context_reader) or not context_reviews_only
                or household_binding is not None):
            raise ValueError("failure context requires the private owner review store")
        self._initiative_failure_context_reader = initiative_failure_context_reader
        self._attention_source_resolver = attention_source_resolver
        # Optional typed software source, attached only by maintenance composition.
        self._private_maintenance_context_reader = None
        self._private_capability_context_reader = private_capability_context_reader
        self._private_review_profile = private_review_profile
        self._private_work_context_reader = private_work_context_reader
        self._context_reviews_only = context_reviews_only
        self._decision_prefix = ("sensory:initiative-review:" + hashlib.sha256(
            initiative_principal_id.encode()).hexdigest()[:24] + ":"
            if context_reviews_only else "sensory:home-assistant:")
        if household_binding is not None:
            self._decision_prefix = "sensory:" + household_binding.event(
                datetime.fromtimestamp(0, tz=UTC)
            ).source_event_id.rsplit(":", 1)[0] + ":"

    def delivered_contact(self, principal, *, now):
        """Only acknowledged Telegram text for the original authorized person."""
        if principal != self._initiative_principal_id or not self.private_contact_allowed():
            return None
        e = operational_events.c
        scope = self._timeline._scope_value
        with self._timeline._engine.connect() as conn:
            self._timeline._scope(conn)
            thread = conn.scalar(sa.select(e.thread_id).where(
                e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                e.thread_id.startswith(self._decision_prefix),
                e.event_type == "PROACTIVE_EXPRESSION_DELIVERED",
                e.occurred_at.between(now - timedelta(hours=24), now),
            ).order_by(e.occurred_at.desc()).limit(1))
        if not thread:
            return None
        return self._verified_contact(thread, principal, now)

    def _verified_contact(self, thread, principal, now):
        events = self._timeline.events(thread)
        receipt = events[-1]
        data = receipt.payload["data"]
        if not isinstance(data, dict):
            return None
        prepared = self._prepared_expression_data(events)
        source = self._event_from_thread(thread)
        _, digest = self._private_contact_authority()
        if (receipt.event_type != "PROACTIVE_EXPRESSION_DELIVERED" or receipt.occurred_at > now
                or data.get("channel") != "telegram" or not data.get("provider_message_id")
                or data["source_event_id"] != prepared["source_event_id"]
                or data["source_event_id"] != source.source_event_id
                or prepared.get("private_contact") != {"owner_principal_id": principal,
                    "mandate_sha256": digest, "source_sha256": self._private_expression_source_sha256(source)}
                or (source.payload.get("review_cause") not in ("private_family_moment", "recent_private_exchange")
                    and not isinstance(source.payload.get("native_completion_source"), dict))):
            return None
        if "native_completion_source" in source.payload:
            import re
            match = re.fullmatch(r"(telegram:[1-9][0-9]*):[1-9][0-9]*", str(data["provider_message_id"]))
            if not match or not timedelta(0) <= now - receipt.occurred_at <= timedelta(hours=24):
                return None
            return receipt.occurred_at, prepared["expression"], {
                **source.payload, "native_contact_destination": match[1]}
        return receipt.occurred_at, prepared["expression"], source.payload

    def family_responses(self, principal, alias, topics, *, now):
        """Read only preferences tied to an acknowledged proposal under the current mandate."""
        if (principal != self._initiative_principal_id or not self.private_contact_allowed()
                or not topics or not alias.startswith("telegram:") or not alias[9:].isdigit()):
            return {}
        from eva.application.telegram_ingress import private_response_kind
        scope = self._timeline._scope_value
        reply, sent, event = (operational_events.alias(name).c for name in ("response", "sent", "origin"))
        data = reply.payload["data"]
        target = data["private_response"]
        ref = event.payload["data"]["payload"]["private_family_source"]
        preference = target["kind"].astext.in_(("mute", "resume"))
        query = sa.select(reply.payload, reply.payload_sha256, reply.occurred_at, sent.thread_id,
            sa.func.row_number().over(partition_by=(ref["topic_binding"].astext, preference),
                order_by=(reply.occurred_at.desc(), reply.sequence.desc(),
                          data["message_id"].as_integer().desc())).label("rank")).where(
            reply.tenant_id == scope.tenant_id, reply.installation_id == scope.installation_id,
            reply.thread_id.startswith("telegram-inbound:"), reply.event_type == "TELEGRAM_INGRESS_ADMITTED",
            data["principal_id"].astext.in_((principal, alias)), data["chat_id"].astext == alias[9:],
            data["sender_id"].astext == alias[9:], data["reply_context_sha256"].astext.is_not(None),
            reply.occurred_at <= now, reply.occurred_at >= sent.occurred_at,
            sent.tenant_id == scope.tenant_id, sent.installation_id == scope.installation_id,
            sent.thread_id.startswith(self._decision_prefix), sent.event_type == "PROACTIVE_EXPRESSION_DELIVERED",
            sent.payload["data"]["provider_message_id"].astext == target["source_ref"].astext,
            event.tenant_id == scope.tenant_id, event.installation_id == scope.installation_id,
            event.thread_id == sent.thread_id, event.sequence == 1, ref["topic_binding"].astext.in_(topics),
        ).subquery()
        with self._timeline._engine.connect() as conn:
            self._timeline._scope(conn)
            rows = conn.execute(sa.select(query).where(query.c.rank == 1)).all()
        result: dict[str, tuple] = {}
        for row in rows:
            if canonical_sha256(row.payload) != bytes(row.payload_sha256).hex():
                raise ValueError("private response hash differs")
            feedback = row.payload["data"]
            control = feedback["private_response"]
            kind = control["kind"]
            if (not control["source_ref"].startswith(alias + ":")
                    or private_response_kind(feedback.get("text") or "") != kind):
                continue
            prior = self._verified_contact(row.thread_id, principal, now)
            if not prior:
                continue
            binding = prior[2].get("private_family_source")
            if not isinstance(binding, dict) or binding.get("topic_binding") not in topics:
                continue
            key = binding["topic_binding"]
            if not isinstance(key, str):
                continue
            existing = result.get(key)
            if not existing or (kind == "mute", row.occurred_at) > (existing[1] == "mute", existing[0]):
                result[key] = (row.occurred_at, kind, binding, bytes(row.payload_sha256).hex())
        return result

    @staticmethod
    def _family_timing_key(source):
        # Only an explicit "later" on an acknowledged proposal transfers a time
        # to a fresh review. Never carry the previous text or a send permission.
        if source.get("deferred") and source.get("response"):
            return canonical_sha256({k: v for k, v in source.items() if k not in ("sources", "answers")})
        return canonical_sha256(source)

    def _next_family_moment(self, connection, scope, now):
        if self._family_reader is not None:
            for binding in self._family_reader.bindings(now):
                suffix, revisit = self._exchange_opportunity(connection, scope, binding, now, family=True)
                if suffix is not None:
                    return suffix, binding, revisit
        return None, None, False

    def refresh_private_family(self, now):
        # Never hold a PostgreSQL lock while waiting for the household provider.
        if self._family_reader is not None and self.private_contact_allowed():
            self._family_reader.refresh(now)

    def _exchange_opportunity(self, connection, scope, source, now, *, family=False):
        """One decision and an optional revisit bound to the exact original evidence."""
        from eva.contracts.timestamps import parse_utc_timestamp
        identity = {"family_episode": source["episode"]} if family else {"private_exchange": source}
        key = str(int(canonical_sha256(identity), 16))
        thread = self._decision_prefix + key
        c, e = operational_checkpoints.c, operational_events.c
        phase = connection.scalar(sa.select(c.phase).where(
            c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id, c.thread_id == thread))
        if phase is None:
            return key, False
        if phase != "will_decided":
            return None, False
        decision = connection.execute(sa.select(e.payload, e.payload_sha256).where(
            e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
            e.thread_id == thread, e.event_type == "WILL_DECIDED"
        ).order_by(e.sequence.desc()).limit(1)).first()
        if decision is None:
            return None, False
        if canonical_sha256(decision.payload) != bytes(decision.payload_sha256).hex():
            raise ValueError("private decision hash differs")
        data = decision.payload["data"]
        when = data.get("exchange_revisit_at")
        if not when or data.get("disposition") != "silence" or now < parse_utc_timestamp(when):
            return None, False
        if family and (data.get("family_revisit_sha256") != self._family_timing_key(source)
                       or now >= parse_utc_timestamp(source["until"])):
            return None, False
        reference = self._family_timing_key(source) if family and source.get("deferred") else source
        revisit_id = str(int(canonical_sha256({"private_revisit": reference}), 16))
        if connection.scalar(sa.select(c.phase).where(
                c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                c.thread_id == self._decision_prefix + revisit_id)) is not None:
            return None, False
        return revisit_id, True

    def _draft_source(self, now, *, live=False):
        """Require a grant, a fresh completed owner job or an approved dated family change."""
        self._draft_unavailable = False
        if (not self.private_followups_only or self._initiative_authorizer is None
                or self._private_capability_context_reader is None
                or self._private_work_context_reader is None):
            return None
        policy, digest = self._initiative_authorizer()
        if "save_private_draft" not in policy.get("digital_work", {}).get("capability_ids", ()):
            return None
        from eva.adapters.postgres.initiative_context import _ordinary_work_snapshot
        try:
            work = _ordinary_work_snapshot(self._private_work_context_reader(now=now), now)
        except Exception:
            self._draft_unavailable = True
            return None  # The private job source is unavailable. Do not schedule from a guess.
        if not work.get("available"):
            self._draft_unavailable = True
            return None
        latest = max((job for job in work["jobs"] if job.get("result_available") is True
                      and job.get("stop_requested") is False and job.get("recent_outcome") is True
                      and job.get("state") in ("succeeded", "verified")),
                     key=lambda job: job.get("completed_at") or "", default=None)
        source = {"mandate_sha256": digest,
                  "completed_spec_sha256": latest["spec_sha256"] if latest else None,
                  "completed_at": latest["completed_at"] if latest else None}
        signal = getattr(self._family_reader, "draft_signal", None)
        current = signal(now, live=live) if callable(signal) and self.private_contact_allowed() else None
        if isinstance(current, tuple) and len(current) == 3 and (not source["completed_at"]
                or datetime.fromisoformat(current[0]) > datetime.fromisoformat(source["completed_at"])):
            return {"mandate_sha256": digest, "family_sha256": current[1], "changed_at": current[0]}
        return source

    def draft_day_context(self, claim, context, *, now):
        """Only the fingerprint is journalled. Resolve the real item again before model access."""
        from eva.contracts.canonical_json import canonical_json_bytes
        proof = claim.event.payload.get("private_draft_source", {}).get("family_sha256")
        if not proof:
            return context
        if self._family_reader is None:
            return context
        signal = self._family_reader.draft_signal(now, live=True)
        if signal is None or signal[1] != proof or not context or not context.get("available"):
            return context
        view = {**context, "current_preparation": signal[2], "sources": list(context["sources"])}
        while view["sources"] and len(canonical_json_bytes(view)) > 4096:
            view["sources"].pop()
            view["truncated"] = True
        return view if len(canonical_json_bytes(view)) <= 4096 else context

    def _draft_current(self, claim, now):
        source = self._draft_source(now, live=True)
        return (source is not None and source == claim.event.payload.get("private_draft_source")
                and claim.thread_id == self._decision_prefix + str(int(canonical_sha256(
                    {"private_draft": source}), 16))
                and claim.event.payload.get("private_capability_context", {}).get(
                    "source_mandate_sha256") == source["mandate_sha256"])

    def schedule_context_review(self, *, now: datetime, source_outcomes: tuple[dict, ...] = (),
                                exchanges_only: bool = False, explain_idle: bool = False) -> str:
        """Serialize fresh occasions and scheduled attention for this audience."""
        if not self._context_reviews_only:
            raise ValueError("context review scheduler requires its private source")
        if self._initiative_authorizer is None:
            return "mandate_unavailable"
        try:
            authority = self._initiative_authorizer()
        except Exception:
            return "mandate_unavailable"
        scope = self._timeline._scope_value
        schedule_prefix = ("sensory:household-initiative:" if self._household_binding is not None
                           else self._decision_prefix)
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            connection.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": schedule_prefix})
            if self._household_binding is not None and self._household_window_active(connection, now=now):
                return "idle"
            c, e = operational_checkpoints.c, operational_events.c
            feedback_source = (self._latest_owner_feedback(connection, now=now)
                               if self._household_binding is None else None)
            feedback_id = None if feedback_source is None else str(int(canonical_sha256(
                {"owner_feedback": feedback_source}), 16))
            if feedback_id is not None and connection.execute(sa.select(c.thread_id).where(
                    c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                    c.thread_id == self._decision_prefix + feedback_id)).first() is not None:
                feedback_source = None
            from eva.adapters.postgres.initiative_attention import pending_attention, attention_suffix
            from eva.contracts.timestamps import parse_utc_timestamp
            attention = pending_attention(connection, self, now=now)
            attention_due = attention is not None and parse_utc_timestamp(attention["effective_at"]) <= now
            from eva.adapters.postgres.initiative_attention import source_attention_trigger
            source_attention = (None if attention is None else
                source_attention_trigger(connection, self, attention, now=now))
            source_changed = bool(source_attention and source_attention.get("change") is not None)
            attention_due = attention_due or source_changed
            # A completed native read returns to the same private decision lane.
            # Its original result identity permits one follow-up, not another
            # timer, tool invocation, or retry of an uncertain decision.
            completion_source = None
            if self._household_binding is None:
                import re
                for outcome in source_outcomes:
                    reported = outcome.get("reported_output")
                    completed_result = (
                        outcome.get("work_outcome", {}).get("state") in {"succeeded", "verified"}
                        and isinstance(reported, dict)
                        and isinstance(reported.get("text"), str) and bool(reported["text"].strip())
                        and re.fullmatch(r"[0-9a-f]{64}", str(reported.get("output_sha256"))) is not None
                        and re.fullmatch(r"[0-9a-f]{64}", str(outcome.get("result_sha256"))) is not None
                    )
                    if self.private_followups_only and not completed_result:
                        continue  # No failed/ambiguous work, even with partial receipts.
                    if not outcome.get("verified_reads") and not completed_result:
                        continue  # An uncertain failure alone is not a new paid review.
                    # A retained completed own result can be used as historical
                    # progress even without an HA receipt. Its prose is not a
                    # verified world fact; original semantic-verification flags stay.
                    outcome_key = ("result_sha256" if outcome.get("result_sha256") is not None
                                   else "outcome_sha256")
                    binding = {k: outcome.get(k) for k in ("work_id", "spec_sha256", outcome_key)}
                    research_evidence = outcome.get("research_evidence_sha256")
                    if research_evidence is not None:
                        if re.fullmatch(r"[0-9a-f]{64}", str(research_evidence)) is None:
                            continue
                        binding["research_evidence_sha256"] = research_evidence
                    if (re.fullmatch(r"work:eva-(?:initiative:[0-9a-f]{64}|resume:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", str(binding["work_id"]))
                            and all(re.fullmatch(r"[0-9a-f]{64}", str(binding[k]))
                                    for k in ("spec_sha256", outcome_key))):
                        completion_id = str(int(canonical_sha256(binding), 16))
                        completed_review = connection.execute(sa.select(c.thread_id).where(
                            c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                            c.thread_id == self._decision_prefix + completion_id)).first()
                        if completed_review is not None:
                            continue  # Already used; a different retained source may still be pending.
                        completion_source = binding
                        break  # Select one never-reviewed source, retaining newest-first order.
            maintenance_observations = ()
            maintenance_source = None
            maintenance_id = None
            if self._household_binding is None and self._private_maintenance_context_reader is not None:
                maintenance_observations = self._private_maintenance_context_reader(
                    connection, scope, self._initiative_principal_id, now)
                if maintenance_observations:
                    offered = maintenance_observations[0]
                    maintenance_source = {k: offered[k] for k in (
                        "source_event_id", "source_sha256", "maintenance_configuration_sha256")}
                    maintenance_id = str(int(canonical_sha256({
                        "component_maintenance_source": maintenance_source}), 16))
                    # Any earlier review that actually offered this exact source
                    # consumes the occasion, including an already-due attention.
                    if connection.execute(sa.select(e.thread_id).where(
                            e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                            e.thread_id.startswith(self._decision_prefix), e.sequence == 1,
                            e.event_type == "SENSORY_EVENT_OBSERVED",
                            e.payload["data"]["payload"]["maintenance_source"]["source_event_id"].astext == offered["source_event_id"],
                            e.payload["data"]["payload"]["maintenance_source"]["source_sha256"].astext == offered["source_sha256"],
                            e.payload["data"]["payload"]["maintenance_source"]["maintenance_configuration_sha256"].astext == offered["maintenance_configuration_sha256"]
                    ).limit(1)).first() is not None:
                        maintenance_source = None
            latest = connection.execute(sa.select(c.phase, c.status, c.updated_at, c.thread_id, c.revision, c.operation_id).where(
                c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                c.thread_id.startswith(schedule_prefix)).order_by(c.updated_at.desc()).limit(1)).first()
            profile_changed = False
            # A lost decision blocks until explicitly abandoned by the owner.
            # Preserve the original interval after abandonment: acknowledgement time
            # is not a new model attempt and must not postpone recovery by an hour.
            if latest is not None:
                terminal = {"will_decided", "will_abandoned", "will_decision_rejected"}
                if self._household_binding is None:
                    terminal |= {"expression_delivered", "expression_expired"}
                if latest.phase == "will_preparation_failed" and latest.status == "needs_help":
                    terminal.add("will_preparation_failed")  # Exhausted source; new occasions may proceed.
                if self._household_binding is not None:
                    terminal |= {"expression_offered", "expression_interrupted", "expression_expired", "will_observation_expired"}
                if (latest.phase == "expression_pending"
                        and now - latest.updated_at > timedelta(minutes=15)):
                    transition_timeline_thread(connection, scope, thread_id=latest.thread_id,
                        expected_revision=latest.revision,
                        checkpoint_id=f"{latest.thread_id}:expression-expired",
                        operation_id=latest.operation_id, phase="expression_expired",
                        status="completed", event_type="PROACTIVE_EXPRESSION_EXPIRED",
                        occurred_at=now, data={"reason": "initiative destination opportunity expired"})
                    return "idle"
                if latest.phase not in terminal:
                    return "idle"
                reviewed_at = latest.updated_at
                if latest.phase == "will_abandoned":
                    reviewed_at = connection.execute(sa.select(e.occurred_at).where(
                        e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                        e.thread_id == latest.thread_id, e.event_type == "WILL_USAGE_UNCERTAIN")
                        .order_by(e.sequence.desc()).limit(1)).scalar_one()
            if self._household_binding is None:
                pending = connection.execute(sa.select(c.thread_id).join(operational_events, sa.and_(
                    c.tenant_id == e.tenant_id, c.installation_id == e.installation_id,
                    c.thread_id == e.thread_id)).where(
                    c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                    e.event_type == "PERSONAL_INTENT_ADOPTED",
                    e.payload["data"]["principal_id"].astext == self._initiative_principal_id,
                    e.payload["data"]["origin"].astext == "eva_initiative",
                    c.phase.not_in(("release_ready", "personal_stopped", "initiative_completed", "initiative_blocked"))
                ).limit(1)).first()
                if pending is not None:
                    return "idle"
            # A distant general review keeps its own time. Only coalesce a
            # conversation if the scheduled review falls in its delivery window.
            if (latest is not None and completion_source is None and not attention_due
                    and attention is not None and feedback_source is None and maintenance_source is None
                    and (not self.private_followups_only
                         or parse_utc_timestamp(attention["effective_at"]) <= now + timedelta(minutes=15))):
                return "idle"
            # Keep eligibility under the existing advisory lock. Neither first
            # boot, a clock tick nor a configuration change is a follow-up.
            exchange_source = None
            draft_source = None
            family = revisit = False
            if (self.private_followups_only and not attention_due
                    and completion_source is None and feedback_source is None):
                reader = self._private_exchange_reader
                contact = self.private_contact_allowed()
                today = reader.local_date(now) if reader is not None and contact else None
                selected = reader.current(now) if reader is not None and today is not None else None
                if selected is not None and selected[0]["local_date"] == today:
                    exchange_id, revisit = self._exchange_opportunity(
                        connection, scope, selected[0], now)
                    # A family-only decision never saw this exchange. Keep the
                    # existing attention/ordinary review fence independent of it.
                    cutoff = reviewed_at if latest is not None else None
                    if exchange_id is not None and latest is not None and not revisit:
                        cutoff = connection.scalar(sa.select(sa.func.max(c.updated_at))
                            .join(operational_events, sa.and_(e.tenant_id == c.tenant_id,
                                e.installation_id == c.installation_id, e.thread_id == c.thread_id))
                            .where(c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                                c.thread_id.startswith(schedule_prefix), e.sequence == 1,
                                e.payload["data"]["payload"]["review_cause"].astext.is_distinct_from(
                                    "private_family_moment")))
                    if exchange_id is not None and (revisit or cutoff is None or
                            parse_utc_timestamp(selected[1]["sources"][0]["occurred_at"]) > cutoff):
                        exchange_source = selected[0]
                if exchange_source is None:
                    # Independent of the latest chat. The broader scheduled-work
                    # context, execution capabilities and memory stay out of scope.
                    if latest is not None and latest.phase == "expression_delivered" and (
                            now - latest.updated_at <= timedelta(minutes=5)):
                        return "idle"
                    if contact:
                        exchange_id, exchange_source, revisit = self._next_family_moment(connection, scope, now)
                    if exchange_source is None:
                        if attention is not None or maintenance_source is not None:
                            return "idle"
                        # Contact cooldown still governs expressions. A newly authorized,
                        # strictly silent work occasion need not wait for another contact.
                        if exchanges_only and (latest is None or self._event_from_thread(
                                latest.thread_id).payload.get("review_cause") not in
                                ("private_family_moment", "recent_private_exchange")):
                            return "idle"
                        draft_source = self._draft_source(now)
                        unavailable = (self._draft_unavailable
                            or (today is not None and getattr(reader, "unavailable", False) is True)
                            or (contact and getattr(self._family_reader, "unavailable", False) is True))
                        empty = "source_unavailable" if unavailable else "no_source"
                        if draft_source is None:
                            return empty if explain_idle else "idle"
                        # A source disappearing or an older result surfacing is not new work.
                        previous = connection.scalar(sa.select(sa.func.max(e.occurred_at)).where(
                            e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                            e.thread_id.startswith(schedule_prefix), e.sequence == 1,
                            e.payload["data"]["payload"]["private_draft_source"]["mandate_sha256"].astext
                                == draft_source["mandate_sha256"]))
                        completed_at = draft_source.get("changed_at") or draft_source.get("completed_at")
                        if previous is not None and (not completed_at
                                or datetime.fromisoformat(completed_at) <= previous):
                            return empty if explain_idle else "idle"
                        exchange_id = str(int(canonical_sha256({"private_draft": draft_source}), 16))
                        if connection.scalar(sa.select(c.thread_id).where(
                                c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                                c.thread_id == self._decision_prefix + exchange_id)) is not None:
                            return empty if explain_idle else "idle"
                    else:
                        family = True
            if exchanges_only and exchange_source is None and draft_source is None and not attention_due:
                return "idle"
            private_capability_context = None
            review_profile = self._private_review_profile if exchange_source is None else None
            if exchange_source is None and self._private_capability_context_reader is not None:
                # Capability metadata is a pure host snapshot, not an inline tool
                # executor. Capture only after unresolved/stop/work/attention gates.
                policy, mandate_sha = self._initiative_authorizer()
                private_capability_context = self._capture_private_capabilities(policy, mandate_sha, now)
                review_profile = "pc-" + canonical_sha256({
                    "base_profile": self._private_review_profile,
                    "capability_configuration_sha256": private_capability_context["configuration_sha256"],
                })
            if (latest is not None and completion_source is None and not attention_due
                    and feedback_source is None and maintenance_source is None and exchange_source is None
                    and draft_source is None):
                profile_changed = (review_profile is not None
                    and self._event_from_thread(latest.thread_id).payload.get("review_profile") != review_profile)
                if not profile_changed and now - reviewed_at < timedelta(hours=1):
                    return "idle"
            window = int(now.timestamp()) // 3600
            # A real installed capability change has its own immutable source.
            # Reusing this hour's ID would silently discard the new profile;
            # overwriting it would rewrite the earlier decision. Stable numeric
            # identity also prevents a restart from resampling this occasion.
            profile_source = (str(int(canonical_sha256({
                "installed_private_review_profile": review_profile,
                "review_window": window}), 16)) if profile_changed else None)
            source_id = self._decision_prefix.removeprefix("sensory:") + (
                attention_suffix(attention) if attention_due else
                completion_id if completion_source is not None else
                feedback_id if feedback_source is not None else
                exchange_id if exchange_source is not None or draft_source is not None else
                maintenance_id if maintenance_source is not None else
                profile_source if profile_source is not None else str(window))
            thread_id = "sensory:" + source_id
            payload: dict = {"review_window": window}
            if feedback_source is not None and not attention_due and completion_source is None:
                payload["feedback_source"] = feedback_source
                payload["review_cause"] = "owner_feedback"
            if review_profile is not None:
                payload["review_profile"] = review_profile
            if private_capability_context is not None:
                payload["review_profile_base"] = self._private_review_profile
                payload["private_capability_context"] = private_capability_context
            if exchange_source is not None:
                payload["review_cause"] = "private_family_moment" if family else "recent_private_exchange"
                payload["private_family_source" if family else "private_exchange_source"] = exchange_source
                if revisit:
                    payload["exchange_revisit"] = True
            elif draft_source is not None:
                payload["review_cause"] = "private_draft_opportunity"
                payload["private_draft_source"] = draft_source
            elif profile_source is not None and not attention_due and completion_source is None:
                payload["review_cause"] = "installed_profile_change"
            if attention_due:
                payload["attention_origin"] = attention
                if source_attention is not None:
                    payload["attention_source"] = source_attention["source"]
                    if source_changed:
                        payload["attention_source_change"] = source_attention["change"]
            elif attention is not None and exchange_source is None:
                payload["pending_attention"] = attention
            if completion_source is not None and not attention_due:
                payload["native_completion_source"] = completion_source
            maintenance_review = (maintenance_source is not None and exchange_source is None and not attention_due
                and completion_source is None and feedback_source is None)
            if maintenance_review:
                payload["review_cause"] = "component_source_changed"
            if self._household_binding is None and exchange_source is None:
                # Capture the bounded source view once in the existing immutable
                # review. Retries and admission retain this original provenance;
                # current service reads remain work for the native executor.
                from eva.adapters.postgres.initiative_context import read_private_initiative_context
                ordinary_work = None
                if self._private_work_context_reader is not None:
                    try:
                        ordinary_work = self._private_work_context_reader(now=now)
                    except Exception:
                        ordinary_work = {"available": False,
                            "reason": "private_work_context_unavailable"}
                    if ordinary_work is None:
                        ordinary_work = {"available": False,
                            "reason": "private_work_context_unavailable"}
                payload["life_context"] = read_private_initiative_context(
                    connection, scope, self._initiative_principal_id, now,
                    ordinary_work=ordinary_work, maintenance_observations=maintenance_observations)
                from eva.adapters.postgres.initiative_attention import annotate_attention_sources
                annotate_attention_sources(connection, self, payload["life_context"],
                    source_outcomes=() if maintenance_review else source_outcomes, now=now)
                # Consume only a source that the final bounded model input really
                # offers. Native read targets keep their existing priority on
                # other occasions; a new software occasion has its own focus.
                offered_maintenance = next((item for item in payload["life_context"]["observations"]
                    if item.get("source") == "component_maintenance"), None)
                if offered_maintenance is not None:
                    payload["maintenance_source"] = {k: offered_maintenance[k] for k in (
                        "source_event_id", "source_sha256", "maintenance_configuration_sha256")}
                elif maintenance_review:
                    raise RuntimeError("new maintenance source displaced from private model input")
            data = {"event_type": "private_opportunity_review", "source": "initiative-review",
                    "source_event_id": source_id, "payload": payload}
            if self._household_binding is not None:
                event = (self._household_binding.attention_event(now, attention) if attention_due
                         else self._household_binding.event(now))
                if source_id != event.source_event_id:
                    raise RuntimeError("household initiative source identity differs")
                data = {"event_type": event.event_type, "source": event.source,
                        "source_event_id": source_id, "payload": event.payload}
            elif authority and authority[0].get("private_contact", {}).get("enabled") is True:
                # Bind the original occasion, outside the payload given to the model.
                # A later grant can have identical contents and a different revision.
                try:
                    data["private_contact_revision"] = self._contact_revision(authority[1])
                except Exception:
                    return "mandate_unavailable"
            if private_capability_context is not None:
                try:
                    _, current_mandate = self._initiative_authorizer()
                except Exception:
                    return "mandate_unavailable"
                if current_mandate != private_capability_context["source_mandate_sha256"]:
                    return "mandate_unavailable"
            try:
                insert_initial_timeline_thread(connection, scope, thread_id=thread_id,
                    checkpoint_id=f"checkpoint:{source_id}:observed", occurred_at=now,
                    data=data, event_type="SENSORY_EVENT_OBSERVED", phase="sensory_observed",
                    status="completed", operation_id=source_id)
            except CheckpointConflict:
                return "idle"
        return "scheduled"

    def _capture_private_capabilities(self, policy, mandate_sha, now):
        """Verify the exact bounded descriptor snapshot; never grant an action."""
        import re
        value = deepcopy(self._private_capability_context_reader(deepcopy(policy), mandate_sha, now))
        required = {"contract", "source_mandate_sha256", "observed_at", "configuration_sha256",
            "classification", "is_execution_permission", "capabilities", "omitted_schema_count",
            "omitted_description_count"}
        if (not isinstance(value, dict) or set(value) != required
                or value["contract"] != "PrivateCapabilityContext/v1"
                or value["source_mandate_sha256"] != mandate_sha
                or not isinstance(mandate_sha, str) or re.fullmatch(r"[0-9a-f]{64}", mandate_sha) is None
                or value["observed_at"] != now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                or value["classification"] != "declared_permitted_not_live_health_or_execution_permission"
                or value["is_execution_permission"] is not False
                or not isinstance(value["capabilities"], list)
                or any(type(value[k]) is not int or value[k] < 0
                       for k in ("omitted_schema_count", "omitted_description_count"))):
            raise ValueError("private capability context binding differs")
        names = [item.get("name") if isinstance(item, dict) else None for item in value["capabilities"]]
        permitted = ({cap["action_name"] for cap in policy["capabilities"]}
                     if policy.get("enabled") is True else set())
        digital = policy.get("digital_work") if policy.get("enabled") is True else None
        if isinstance(digital, dict) and digital.get("enabled") is not False:
            permitted.update(digital.get("capability_ids", ()))
        if (any(not isinstance(name, str) or not name for name in names)
                or len(names) != len(set(names)) or set(names) != permitted
                or len(canonical_json_bytes(value)) > 8192
                or value["configuration_sha256"] != canonical_sha256({
                    key: item for key, item in value.items() if key not in {"observed_at", "configuration_sha256"}})):
            raise ValueError("private capability context content differs")
        return value

    def _matches_household_event(self, event: SensoryEvent) -> bool:
        binding = self._household_binding
        if binding is None:
            return False
        matches = getattr(binding, "matches_event", None)
        return matches(event) is True if callable(matches) else event == binding.event(event.occurred_at)

    def next_household_observation(self, *, now: datetime) -> SensoryEvent | None:
        """Select a fresh retained original, without impersonating an owner turn.

        Routine actuator telemetry follows the same model-free silence rule as
        the existing sensory worker. Old/claimed/uncertain events are untouched.
        """
        if self._household_binding is None:
            raise ValueError("household observation routing requires a household binding")
        self._initiative_authorizer()
        from eva.application.free_will import _bounded_routine_decision
        c, e = operational_checkpoints.c, operational_events.c
        scope = self._timeline._scope_value
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            connection.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": "sensory:household-initiative:"})
            if self._household_window_active(connection, now=now, allow_prospective=True):
                return None
            from eva.adapters.postgres.initiative_attention import pending_attention
            from eva.contracts.timestamps import parse_utc_timestamp
            attention = pending_attention(connection, self, now=now)
            if attention is not None and parse_utc_timestamp(attention["effective_at"]) <= now:
                return None  # The same scheduler handles due attention before fresh telemetry.
            rows = connection.execute(sa.select(
                operational_checkpoints, e.payload.label("source_payload"),
                e.payload_sha256.label("source_sha256"), e.occurred_at.label("source_at"),
            ).join(operational_events, sa.and_(
                c.tenant_id == e.tenant_id, c.installation_id == e.installation_id,
                c.thread_id == e.thread_id, e.sequence == 1,
            )).where(
                c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                c.thread_id.startswith("sensory:home-assistant:"),
                c.phase == "sensory_observed", c.status == "completed",
                e.event_type == "SENSORY_EVENT_OBSERVED", e.occurred_at <= now,
                e.payload["data"]["event_type"].astext.in_(("state_changed", "household_observation_batch")),
                e.occurred_at >= now - self._observation_freshness,
            ).order_by(e.occurred_at.desc(), c.thread_id).limit(32)
                .with_for_update(of=operational_checkpoints, skip_locked=True)).mappings().all()
            pending = []
            for row in rows:
                event = self._retained_household_observation(row)
                decision = _bounded_routine_decision(event)
                if decision is None:
                    pending.append((row, event))
                    continue
                transition_timeline_thread(connection, scope, thread_id=row["thread_id"],
                    expected_revision=row["revision"],
                    checkpoint_id=f"{row['thread_id']}:routine-silence:{row['revision'] + 1}",
                    operation_id=row["operation_id"], phase="will_decided", status="completed",
                    event_type="WILL_DECIDED", occurred_at=now,
                    data={"disposition": "silence", "entity_id": event.payload.get("entity_id"),
                          "expression": None, "provider": decision.provider, "reason": decision.reason,
                          "shadow_mode": True, "source_event_id": event.source_event_id,
                          "urgency": 0, "usage": None}, retry_count=0)
            # Recover an already-created batch after interruption; never reassign
            # its original members or create another model owner for them.
            existing = next((event for _, event in pending
                             if event.event_type == "household_observation_batch"), None)
            if existing is not None:
                return existing
            selected, members, keys = _select_household_observation_members(
                [event for _, event in pending], self._household_binding,
                truncated_at=rows[-1]['source_at'] if len(rows) == 32 else None)
            if not selected:
                return None
            if len(pending) == 1:
                return selected[0]
            if len(pending) > 1:
                payload = {"observations": members, "selection_limit": 16,
                           "historical_observations_not_live_proof": True}
                source_id = "home-assistant:initiative-batch:" + canonical_sha256(payload)
                batch = SensoryEvent("home_assistant", source_id, "household_observation_batch",
                    min(event.occurred_at for event in selected), payload)
                thread = "sensory:" + source_id
                insert_initial_timeline_thread(connection, scope, thread_id=thread,
                    checkpoint_id=thread + ":observed", occurred_at=batch.occurred_at,
                    data={"source": batch.source, "source_event_id": source_id,
                          "event_type": batch.event_type, "payload": payload},
                    event_type="SENSORY_EVENT_OBSERVED", phase="sensory_observed",
                    status="completed", operation_id=source_id)
                for row, event in pending:
                    if _household_observation_selection_key(event) not in keys:
                        continue
                    transition_timeline_thread(connection, scope, thread_id=row["thread_id"],
                        expected_revision=row["revision"],
                        checkpoint_id=f"{row['thread_id']}:household-grouped:{row['revision'] + 1}",
                        operation_id=row["operation_id"], phase="will_household_grouped", status="completed",
                        event_type="SENSORY_EVENT_HOUSEHOLD_GROUPED", occurred_at=now,
                        data={"group_thread_id": thread, "source_payload_sha256": bytes(row["source_sha256"]).hex(),
                              "latest_state_selected": event in selected, "replayed": False},
                        retry_count=row["retry_count"])
                return batch
        return None

    def _household_recovery_authority(self):
        """Reuse current ordinary household authority, never an extra grant."""
        if self._household_binding is None or not callable(self._initiative_authorizer):
            return None
        try:
            policy, digest = self._initiative_authorizer()
            if (policy.get("enabled") is True and isinstance(digest, str)
                    and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)):
                return digest
        except Exception:
            pass
        return None

    @staticmethod
    def _household_original_ids(event):
        observation = event.payload["observation"]
        members = (observation["payload"]["observations"]
                   if observation["event_type"] == "household_observation_batch" else [observation])
        return {(item["source"], item["source_event_id"]) for item in members}

    def _household_recovery_state(self, connection, *, excluding_thread=None):
        """Return a single unspent failure anchor; unknown history stays closed.

        A link lives on the NEW model admission. Old failure events, costs and
        operator recovery remain unchanged. Only its measured decision releases
        that consumed slot; merely abandoning or stopping the successor does not.
        """
        scope, c, e = self._timeline._scope_value, operational_checkpoints.c, operational_events.c
        query = sa.select(operational_checkpoints).where(c.tenant_id == scope.tenant_id,
            c.installation_id == scope.installation_id,
            c.thread_id.startswith("sensory:household-initiative:"),
            c.phase.in_(("will_model_started", "will_usage_uncertain")))
        if excluding_thread is not None:
            query = query.where(c.thread_id != excluding_thread)
        rows = connection.execute(query).mappings().all()
        if not rows:
            return False, None
        authority = self._household_recovery_authority()
        if authority is None:
            return True, None

        def history(thread):
            events = connection.execute(sa.select(operational_events).where(
                e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                e.thread_id == thread).order_by(e.sequence)).all()
            if (not events or events[0].event_type != "SENSORY_EVENT_OBSERVED"
                    or any(event.sequence != index or canonical_sha256(event.payload)
                           != bytes(event.payload_sha256).hex()
                           for index, event in enumerate(events, 1))):
                raise ValueError("household recovery history differs")
            source_data = events[0].payload["data"]
            original = SensoryEvent(source_data["source"], source_data["source_event_id"],
                source_data["event_type"], events[0].occurred_at, source_data["payload"])
            if (not self._matches_household_event(original)
                    or original.event_type != "household_observation_review"):
                raise ValueError("household recovery source differs")
            return events, original

        candidates = []
        try:
            for row in rows:
                if row["phase"] != "will_usage_uncertain" or row["status"] != "needs_help":
                    return True, None
                events, original = history(row["thread_id"])
                failed, started = events[-1], events[-2]
                data = failed.payload["data"]
                proof = data.get("local_model_end")
                expected = {"contract": "SensoryLocalModelReturn/v1",
                    "source_event_id": original.source_event_id, "operation_id": row["operation_id"],
                    "claim_revision": started.sequence, "error_fingerprint": data.get("failure_fingerprint")}
                start_data = started.payload["data"]
                if (failed.event_type != "WILL_USAGE_UNCERTAIN" or failed.sequence != row["revision"]
                        or failed.checkpoint_id != row["checkpoint_id"]
                        or started.event_type != "WILL_MODEL_STARTED" or proof != expected
                        or data.get("usage") is not None
                        or start_data.get("household_recovery_contract") != "HouseholdProspectiveRecovery/v1"
                        or start_data.get("owner_mandate_sha256") != authority
                        or "recovery_predecessor" in start_data):
                    return True, None
                predecessor = {"contract": "HouseholdProspectiveRecovery/v1",
                    "thread_id": row["thread_id"], "revision": failed.sequence,
                    "failure_sha256": bytes(failed.payload_sha256).hex(),
                    "source_sha256": bytes(events[0].payload_sha256).hex(),
                    "source_event_id": original.source_event_id,
                    "owner_mandate_sha256": authority,
                    "household_policy_sha256": self._household_binding.policy_sha256,
                    "failed_at": failed.occurred_at.isoformat()}
                links = connection.execute(sa.select(operational_events).where(
                    e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                    e.event_type == "WILL_MODEL_STARTED",
                    e.payload["data"]["recovery_predecessor"]["thread_id"].astext == row["thread_id"])).all()
                if not links:
                    candidates.append(predecessor)
                    continue
                if len(links) != 1:
                    return True, None
                link = links[0]
                successor, source = history(link.thread_id)
                if (link.payload["data"].get("recovery_predecessor") != predecessor
                        or canonical_sha256(link.payload) != bytes(link.payload_sha256).hex()
                        or not self._household_original_ids(source).isdisjoint(
                            self._household_original_ids(original))):
                    return True, None
                from eva.application.conversation import ConversationModelUsage
                completed = [event for event in successor
                             if event.event_type == "WILL_DECIDED" and event.sequence > link.sequence]
                if len(completed) != 1:
                    return True, None
                usage = ConversationModelUsage.from_wire(completed[0].payload["data"]["usage"])
                if (usage.measurement != "measured" or usage.model_attempts < 1
                        or completed[0].payload["data"].get("source_event_id") != source.source_event_id):
                    return True, None
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            return True, None
        return (True, None) if len(candidates) > 1 else (False, candidates[0] if candidates else None)

    def fail_after_model_return(self, claim, error, *, now):
        """Called only after the worker's concrete synchronous invocation ends."""
        self.fail(claim, error, now=now, _local_model_returned=True)

    def _recent_household_starts(self, now: datetime, interval: timedelta):
        scope, e = self._timeline._scope_value, operational_events.c
        return sa.select(e.occurred_at).where(e.tenant_id == scope.tenant_id,
            e.installation_id == scope.installation_id, e.thread_id.startswith("sensory:household-initiative:"),
            e.event_type == "WILL_MODEL_STARTED", e.occurred_at > now - interval, e.occurred_at <= now)

    def resume_household_interval(self, *, now: datetime, interval: timedelta) -> datetime | None:
        """Restore pacing across devices. Never extend the lifetime of an observation."""
        if self._household_binding is None or interval < timedelta(0):
            raise ValueError("invalid household review interval")
        window = max(self._observation_freshness, interval)
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            query = self._recent_household_starts(now, window)
            latest = connection.scalar(query.order_by(operational_events.c.occurred_at.desc()).limit(1))
        self._household_interval = window
        return latest

    def _household_window_active(self, connection, *, now: datetime, excluding_thread: str | None = None, allow_prospective: bool = False) -> bool:
        """Check again under the shared lock, including work queued before a restart."""
        e = operational_events.c
        query = self._recent_household_starts(now, self._household_interval)
        if excluding_thread is not None:
            query = query.where(e.thread_id != excluding_thread)
        if connection.execute(query.limit(1)).first() is not None:
            return True
        blocked, predecessor = self._household_recovery_state(connection, excluding_thread=excluding_thread)
        return blocked or (predecessor is not None and not allow_prospective)

    @staticmethod
    def _retained_household_observation(row) -> SensoryEvent:
        payload = row["source_payload"]
        if canonical_sha256(payload) != bytes(row["source_sha256"]).hex():
            raise RuntimeError("household observation source hash differs")
        data = payload.get("data")
        if (not isinstance(data, dict)
                or data.get("source") not in {"home_assistant", "home-assistant"}
                or not isinstance(data.get("source_event_id"), str)
                or row["thread_id"] != "sensory:" + data["source_event_id"]
                or not isinstance(data.get("event_type"), str)
                or not isinstance(data.get("payload"), dict)):
            raise ValueError("household observation source differs")
        return SensoryEvent(data["source"], data["source_event_id"], data["event_type"],
                            row["source_at"], data["payload"])

    def schedule_household_observation(self, event: SensoryEvent, *, now: datetime) -> str:
        """Route one exact original and its household decision in one transaction."""
        if self._household_binding is None:
            raise ValueError("household observation requires a household binding")
        self._initiative_authorizer()
        if (not isinstance(event, SensoryEvent) or event.occurred_at > now
                or now - event.occurred_at > self._observation_freshness):
            raise ValueError("household observation is not fresh")
        wrapper = self._household_binding.observation_event(event)
        if (not self._matches_household_event(wrapper)
                or not ("sensory:" + wrapper.source_event_id).startswith(self._decision_prefix)):
            raise ValueError("household observation wrapper differs")
        scope = self._timeline._scope_value
        c, e = operational_checkpoints.c, operational_events.c
        original_thread = "sensory:" + event.source_event_id
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            connection.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": "sensory:household-initiative:"})
            row = connection.execute(sa.select(
                operational_checkpoints, e.payload.label("source_payload"),
                e.payload_sha256.label("source_sha256"), e.occurred_at.label("source_at"),
            ).join(operational_events, sa.and_(
                c.tenant_id == e.tenant_id, c.installation_id == e.installation_id,
                c.thread_id == e.thread_id, e.sequence == 1,
            )).where(c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                c.thread_id == original_thread, e.event_type == "SENSORY_EVENT_OBSERVED")
                .with_for_update(of=operational_checkpoints)).mappings().one_or_none()
            if row is None:
                return "source_unavailable"
            if self._retained_household_observation(row) != event:
                raise ValueError("household observation does not match retained source")
            if row["phase"] == "will_household_routed":
                return "already_routed"
            if row["phase"] != "sensory_observed" or row["status"] != "completed":
                return "source_unavailable"
            if self._household_window_active(connection, now=now, allow_prospective=True):
                return "window_pending"
            from eva.adapters.postgres.initiative_attention import pending_attention
            from eva.contracts.timestamps import parse_utc_timestamp
            attention = pending_attention(connection, self, now=now)
            if attention is not None and parse_utc_timestamp(attention["effective_at"]) <= now:
                return "attention_pending"
            thread = "sensory:" + wrapper.source_event_id
            insert_initial_timeline_thread(connection, scope, thread_id=thread,
                checkpoint_id=thread + ":observed", occurred_at=wrapper.occurred_at,
                data={"source": wrapper.source, "source_event_id": wrapper.source_event_id,
                      "event_type": wrapper.event_type, "payload": wrapper.payload},
                event_type="SENSORY_EVENT_OBSERVED", phase="sensory_observed",
                status="completed", operation_id=wrapper.source_event_id)
            transition_timeline_thread(connection, scope, thread_id=original_thread,
                expected_revision=row["revision"],
                checkpoint_id=f"{original_thread}:household-routed:{row['revision'] + 1}",
                operation_id=row["operation_id"], occurred_at=now, phase="will_household_routed",
                status="completed", event_type="SENSORY_EVENT_HOUSEHOLD_ROUTED",
                data={"household_review_thread_id": thread,
                      "household_binding": self._household_binding.to_payload(),
                      "source_payload_sha256": bytes(row["source_sha256"]).hex(),
                      "replayed": False}, retry_count=row["retry_count"])
        return "scheduled"

    def attention_source_binding(self, claim):
        """Recover only a due attention's exact original native completion source."""
        if (not self._context_reviews_only or self._household_binding is not None
                or claim.event.source != "initiative-review"
                or not claim.thread_id.startswith(self._decision_prefix)):
            raise ValueError("attention source requires its private owner review")
        self._initiative_authorizer()
        return self._attention_origin(claim.event).payload.get("native_completion_source")

    def _attention_origin(self, event):
        from eva.application.resident_attention import validate_attention_reference
        reference = event.payload.get("attention_origin")
        validate_attention_reference(reference, prefix=self._decision_prefix)
        original = self._event_from_thread(reference["origin_thread_id"])
        if original.source != "initiative-review":
            raise ValueError("attention original source differs")
        return original

    def private_exchange_context(self, event, *, now, live=False):
        """Resolve just the selected source. No channel or evidence substitution."""
        if event.payload.get("review_cause") == "private_family_moment":
            if self._family_reader is None or not self.private_contact_allowed():
                return None
            return self._family_reader.context(event.payload.get("private_family_source"), now, live=live)
        if (self._private_exchange_reader is None or event.source != "initiative-review"
                or event.payload.get("review_cause") != "recent_private_exchange"
                or not self.private_contact_allowed()):
            return None
        selected = self._private_exchange_reader.current(now)
        if selected is None or selected[0] != event.payload.get("private_exchange_source"):
            return None
        return selected[1]

    def contact_revision_current(self, claim) -> bool:
        if not self._context_reviews_only or self._household_binding is not None:
            return True
        observation = self._timeline.events(claim.thread_id)[0].payload.get("data")
        if not isinstance(observation, dict):
            return False
        if "private_contact_revision" not in observation:
            # Historical or contact-disabled observations cannot pass the send guard.
            return True
        revision = observation["private_contact_revision"]
        current = self._timeline.load("initiative-mandate:" + str(self._initiative_principal_id))
        return type(revision) is int and revision == current.revision and current.status == "active"

    def cancel_superseded_attention(self, claim, *, now: datetime, check_only: bool = False) -> bool:
        """Cancel only an undispatched due event whose original choice was replaced/stopped."""
        reference = claim.event.payload.get("attention_origin")
        feedback_source = claim.event.payload.get("feedback_source")
        maintenance_source = (claim.event.payload.get("maintenance_source")
            if claim.event.payload.get("review_cause") == "component_source_changed" else None)
        # Retire pre-upgrade clock-only observations without a model call.
        # Do not skip them in claim_next: an unclaimed head blocks newer work.
        exchange = claim.event.payload.get("review_cause") in ("recent_private_exchange", "private_family_moment")
        draft = claim.event.payload.get("review_cause") == "private_draft_opportunity"
        unsupported = (self.private_followups_only and not exchange and reference is None
            and feedback_source is None and claim.event.payload.get("native_completion_source") is None)
        stale_result = False
        if self.private_followups_only:
            origin = self._attention_origin(claim.event) if reference is not None else claim.event
            result = origin.payload.get("native_completion_source")
            stale_result = ((reference is not None and origin.payload.get("review_cause") == "private_draft_opportunity")
                            or (result is not None and not self.private_result_current(result, now)))
        stale_contact = not self.contact_revision_current(claim)
        if (not stale_contact and not stale_result and not unsupported and not exchange and reference is None
                and feedback_source is None and maintenance_source is None):
            return False
        if not self._context_reviews_only or not claim.thread_id.startswith(self._decision_prefix):
            raise ValueError("attention claim audience differs")
        self._initiative_authorizer()
        from eva.adapters.postgres.initiative_attention import pending_attention, attention_suffix
        scope = self._timeline._scope_value
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            schedule_prefix = ("sensory:household-initiative:" if self._household_binding is not None
                               else self._decision_prefix)
            connection.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": schedule_prefix})
            if stale_contact:
                cancellation_reason = "private_contact_revision_changed"
            elif stale_result:
                cancellation_reason = "private_result_source_changed"
            elif exchange:
                if self.private_exchange_context(claim.event, now=now) is not None:
                    return False
                cancellation_reason = "private_exchange_changed_or_expired"
            elif draft:
                if self._draft_current(claim, now):
                    return False
                cancellation_reason = "private_draft_source_changed"
            elif unsupported:
                cancellation_reason = "no_private_followup_source"
            elif maintenance_source is not None:
                if self._maintenance_review_source_current(connection, maintenance_source, now=now):
                    return False
                cancellation_reason = "maintenance_source_or_policy_changed"
            elif feedback_source is not None:
                if self._latest_owner_feedback(connection, now=now) == feedback_source:
                    return False
                cancellation_reason = "owner_feedback_replaced_or_expired"
            else:
                current = pending_attention(connection, self, now=now, include_consumed=True)
                cancellation_reason = "attention_replaced_or_origin_stopped"
                if current == reference and claim.thread_id == self._decision_prefix + attention_suffix(reference):
                    from eva.adapters.postgres.initiative_attention import source_attention_trigger
                    selected_source = claim.event.payload.get("attention_source")
                    fresh = source_attention_trigger(connection, self, reference, now=now)
                    if (not isinstance(selected_source, dict) or selected_source.get("available") is not True
                            or fresh is not None and fresh["source"]["available"] is True):
                        return False
                    cancellation_reason = "attention_source_configuration_changed"
            if check_only:
                return True
            transition_timeline_thread(connection, scope, thread_id=claim.thread_id,
                expected_revision=claim.revision, operation_id=claim.operation_id,
                checkpoint_id=f"{claim.thread_id}:attention-cancelled:{claim.revision + 1}",
                event_type="WILL_ATTENTION_CANCELLED", phase="will_decided", status="completed",
                occurred_at=now, data={"reason": cancellation_reason,
                    "provider_dispatched": False, "source_event_id": claim.event.source_event_id})
        return True

    def previous_private_silence(self, claim, *, now: datetime) -> dict | None:
        """Use only the preceding, clean, measured decision in this owner lane."""
        if (not self._context_reviews_only or self._household_binding is not None
                or not claim.thread_id.startswith(self._decision_prefix)
                or claim.revision != 2 or claim.retry_count != 0):
            return None
        scope = self._timeline._scope_value
        c, e = operational_checkpoints.c, operational_events.c
        with self._timeline._engine.connect() as connection:
            self._timeline._scope(connection)
            row = connection.execute(sa.select(c.phase, c.status, c.revision,
                c.updated_at, e.event_type, e.payload, e.payload_sha256).join(
                operational_events, sa.and_(e.tenant_id == c.tenant_id,
                    e.installation_id == c.installation_id, e.thread_id == c.thread_id,
                    e.sequence == c.revision),
            ).where(c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                c.thread_id.startswith(self._decision_prefix), c.thread_id != claim.thread_id,
            ).order_by(c.updated_at.desc(), c.thread_id).limit(1)).first()
        if (row is None or row.phase != "will_decided" or row.status != "completed"
                or row.revision != 4 or row.event_type != "WILL_DECIDED"
                or row.updated_at >= claim.event.occurred_at
                or now - row.updated_at > timedelta(minutes=90)):
            return None
        digest = bytes(row.payload_sha256).hex()
        if canonical_sha256(row.payload) != digest:
            return None
        data = row.payload["data"]
        usage = data.get("usage") or {}
        provenance = data.get("memory_search_context") or {}
        input_digest = provenance.get("private_review_input_sha256")
        if (not isinstance(input_digest, str) or len(input_digest) != 64
                or data.get("disposition") != "silence" or data.get("urgency") != 0
                or any(key in data for key in ("initiative", "next_attention", "feedback_application"))
                or usage.get("measurement") != "measured"
                or usage.get("model_attempts") != 1 or usage.get("tool_calls") != 1
                or not usage.get("input_tokens") or "reused_decision_sha256" in provenance):
            return None
        return {"input_sha256": input_digest, "decision_sha256": digest}

    def stale_historical_observation(self, claim: SensoryDecisionClaim, *, now: datetime) -> bool:
        """Deterministically retire aged historical batches or repeated pre-model reclaim loops."""
        if self._context_reviews_only or self._household_binding is not None:
            return False
        event = claim.event
        if event.source not in {"home-assistant", "home_assistant"}:
            return False
        history_events = self._timeline.events(claim.thread_id)
        reclaim_count = sum(1 for item in history_events if item.event_type == "WILL_EVALUATION_RECLAIMED")
        if reclaim_count >= 2:
            return True
        if self._max_historical_batch_age is None:
            return False
        cutoff = now - self._max_historical_batch_age
        from eva.contracts.timestamps import parse_utc_timestamp

        members = None
        if event.event_type == "historical_observation_batch":
            members = event.payload.get("historical_observations")
        elif event.event_type == "observation_revalidated":
            hist = event.payload.get("historical_observation")
            hist_payload = hist.get("payload") if isinstance(hist, dict) else None
            if isinstance(hist_payload, dict):
                members = hist_payload.get("historical_observations")
            if members is None and history_events:
                if history_events[0].occurred_at < cutoff:
                    return True
        if isinstance(members, list) and members:
            if task_runtime.engine is not None and getattr(task_runtime.engine, "SENSORY_AGE_VERSION", None) == 1:
                return task_runtime.engine.stale_batch(members, cutoff, parse_utc_timestamp)
            newest_member_at: datetime | None = None
            for member in members:
                occ_str = member.get("occurred_at") if isinstance(member, dict) else None
                if not isinstance(occ_str, str):
                    continue
                try:
                    parsed = parse_utc_timestamp(occ_str[:-6] + "Z" if occ_str.endswith("+00:00") else occ_str)
                except Exception:
                    continue
                if newest_member_at is None or parsed > newest_member_at:
                    newest_member_at = parsed
            if newest_member_at is not None and newest_member_at < cutoff:
                return True
        elif event.event_type != "observation_revalidated" and event.occurred_at < cutoff:
            return True
        return False

    def previous_sensory_silence(self, claim: SensoryDecisionClaim, *, now: datetime) -> dict[str, str] | None:
        """Deduplicate passive `(entity_id, state_digest)` states that recently settled as silence."""
        if (
            self._context_reviews_only
            or self._household_binding is not None
            or self._deduplicate_silence.total_seconds() <= 0
        ):
            return None
        key = passive_sensory_state_key(claim.event)
        if key is None:
            return None
        entity_id, state_digest = key
        cached = self._recent_sensory_silences.get(entity_id)
        if cached is not None:
            cached_digest, decided_at = cached
            if cached_digest == state_digest and timedelta(0) <= now - decided_at <= self._deduplicate_silence:
                return {"entity_id": entity_id, "state_digest": state_digest}
        scope = self._timeline._scope_value
        c, e = operational_checkpoints.c, operational_events.c
        with self._timeline._engine.connect() as connection:
            self._timeline._scope(connection)
            row = connection.execute(
                sa.select(c.thread_id, c.updated_at, e.payload, e.payload_sha256)
                .join(
                    operational_events,
                    sa.and_(
                        e.tenant_id == c.tenant_id,
                        e.installation_id == c.installation_id,
                        e.thread_id == c.thread_id,
                        e.sequence == c.revision,
                    ),
                )
                .where(
                    c.tenant_id == scope.tenant_id,
                    c.installation_id == scope.installation_id,
                    c.thread_id.startswith(self._decision_prefix),
                    c.thread_id != claim.thread_id,
                    c.phase == "will_decided",
                    c.status == "completed",
                    c.updated_at <= now,
                    c.updated_at >= now - self._deduplicate_silence,
                    e.event_type == "WILL_DECIDED",
                    e.payload["data"]["entity_id"].astext == entity_id,
                )
                .order_by(c.updated_at.desc(), c.thread_id.desc())
                .limit(1)
            ).first()
        if row is None or canonical_sha256(row.payload) != bytes(row.payload_sha256).hex():
            return None
        raw_data = row.payload.get("data")
        data = raw_data if isinstance(raw_data, dict) else {}
        if data.get("disposition") != "silence" or data.get("provider") == "eva:proactive-cooldown":
            return None
        prior_digest = data.get("state_digest")
        if not isinstance(prior_digest, str) or len(prior_digest) != 64:
            try:
                prior_key = passive_sensory_state_key(self._event_from_thread(row.thread_id, latest=True))
                prior_digest = None if prior_key is None else prior_key[1]
            except Exception:
                prior_digest = None
        if prior_digest != state_digest:
            return None
        self._recent_sensory_silences[entity_id] = (state_digest, row.updated_at)
        return {"entity_id": entity_id, "state_digest": state_digest}

    def _maintenance_review_source_current(self, connection, source, *, now):
        if self._household_binding is not None or self._private_maintenance_context_reader is None:
            return False
        values = self._private_maintenance_context_reader(
            connection, self._timeline._scope_value, self._initiative_principal_id, now)
        return bool(values) and isinstance(source, dict) and all(values[0].get(k) == v for k, v in source.items())

    def context_review_claim_is_current(
        self, claim, *, now: datetime, check_carried_maintenance: bool = False,
    ) -> bool:
        if not self._context_reviews_only or not claim.thread_id.startswith(self._decision_prefix):
            return False
        state = self._timeline.load(claim.thread_id)
        if (claim.event.payload.get("review_cause") == "private_draft_opportunity"
                and not self._draft_current(claim, now)):
            return False
        maintenance = claim.event.payload.get("maintenance_source")
        if (claim.event.payload.get("review_cause") == "component_source_changed"
                or (check_carried_maintenance and maintenance is not None)):
            with self._timeline._engine.connect() as connection:
                self._timeline._scope(connection)
                if not self._maintenance_review_source_current(
                        connection, maintenance, now=now):
                    return False
        if check_carried_maintenance and self._event_from_thread(claim.thread_id) != claim.event:
            return False
        if (claim.event.payload.get("review_cause") in ("recent_private_exchange", "private_family_moment")
                and self.private_exchange_context(claim.event, now=now) is None):
            return False
        source = claim.event.payload.get("feedback_source")
        if source is not None:
            with self._timeline._engine.connect() as connection:
                self._timeline._scope(connection)
                if self._latest_owner_feedback(connection, now=now) != source:
                    return False
        return (state.phase == "will_model_started" and state.status == "active"
                and state.revision == claim.revision and state.deadline is not None
                and state.deadline > now)

    def _contact_revision(self, digest):
        state, history = self._timeline.load_with_events(
            "initiative-mandate:" + str(self._initiative_principal_id))
        admitted = history[-1].payload.get("data")
        if (state.status != "active" or state.phase not in ("admitted", "initiative_mandate_admitted")
                or not isinstance(admitted, dict) or admitted.get("mandate_sha256") != digest):
            raise ValueError("private contact mandate differs")
        return state.revision

    def _check_contact_revision(self, observation, digest):
        revision = observation.payload["data"].get("private_contact_revision")
        if type(revision) is not int or revision != self._contact_revision(digest):
            raise ValueError("private contact requires a fresh review after a mandate change")

    def _private_contact_authority(self):
        if (not self._context_reviews_only or self._household_binding is not None
                or self._initiative_authorizer is None):
            raise ValueError("private contact requires its owner review source")
        policy, digest = self._initiative_authorizer()
        contact = policy.get("private_contact")
        if (policy.get("enabled") is not True or not isinstance(contact, dict)
                or set(contact) != {"enabled", "channel", "owner_principal_id"}
                or contact["enabled"] is not True or contact["channel"] != "telegram"
                or contact["owner_principal_id"] != self._initiative_principal_id):
            raise ValueError("private contact is not currently authorized")
        return policy, digest

    def private_contact_allowed(self) -> bool:
        """Current owner opt-in only; never expose a household review privately."""
        try:
            self._private_contact_authority()
            return True
        except Exception:
            return False

    @staticmethod
    def _private_expression_source_sha256(event):
        return canonical_sha256({"source": event.source,
            "source_event_id": event.source_event_id, "event_type": event.event_type,
            "occurred_at": event.occurred_at.isoformat(), "payload": event.payload})

    def _validate_private_expression(self, thread_id, prepared, *, now, live=False):
        _, digest = self._private_contact_authority()
        events = self._timeline.events(thread_id)
        event = self._observed_event(events)
        self._check_contact_revision(events[0], digest)
        if (not thread_id.startswith(self._decision_prefix)
                or thread_id != "sensory:" + event.source_event_id
                or event.source != "initiative-review"
                or event.event_type != "private_opportunity_review"
                or not timedelta(0) <= now - event.occurred_at <= timedelta(minutes=15)
                or (event.payload.get("review_cause") in ("recent_private_exchange", "private_family_moment")
                    and self.private_exchange_context(event, now=now, live=live) is None)
                or prepared.get("source_event_id") != event.source_event_id
                or prepared.get("private_contact") != {
                    "owner_principal_id": self._initiative_principal_id,
                    "mandate_sha256": digest,
                    "source_sha256": self._private_expression_source_sha256(event)}):
            raise ValueError("private expression source or current authority differs")

    def private_result_current(self, ref, now):
        if self._family_reader is None:
            return False
        try:
            return self._family_reader.result_current(ref, now) is True
        except Exception:
            return False

    def authorize_private_expression(self, claim, *, now):
        """Recheck the immutable private claim and live owner policy before transport."""
        prepared = self._prepared_expression(claim.thread_id)
        from time import monotonic
        started = monotonic()
        self._validate_private_expression(claim.thread_id, prepared, now=now, live=True)
        event = self._event_from_thread(claim.thread_id)
        origin = self._attention_origin(event) if "attention_origin" in event.payload else event
        if origin.payload.get("review_cause") == "private_draft_opportunity":
            raise CheckpointConflict("a silent draft opportunity cannot authorize contact")
        completion = origin.payload.get("native_completion_source")
        if completion is not None and not self.private_result_current(completion, now):
            raise CheckpointConflict("private result or original plan is no longer current")
        if completion is not None or event.payload.get("review_cause") == "private_family_moment":
            now += timedelta(seconds=monotonic() - started)
            self._validate_private_expression(claim.thread_id, prepared, now=now)
        state = self._timeline.load(claim.thread_id)
        if (state.phase != "expression_claimed" or state.status != "active"
                or state.revision != claim.revision or state.retry_count != claim.retry_count
                or state.operation_id != claim.operation_id or state.deadline is None
                or state.deadline <= now
                or prepared["source_event_id"] != claim.source_event_id
                or prepared["expression"] != claim.text or prepared["urgency"] != claim.urgency):
            raise CheckpointConflict("private expression claim is stale or differs")
        # Source validation above may itself have overlapped an owner revision.
        observation = self._timeline.events(claim.thread_id)[0]
        _, digest = self._private_contact_authority()
        self._check_contact_revision(observation, digest)

    def fail_before_expression_send(self, claim, error, *, now):
        """The live host guard failed before transport; retire, never replay this text."""
        if (not self._context_reviews_only or self._household_binding is not None
                or not claim.thread_id.startswith(self._decision_prefix)):
            raise ValueError("private expression rejection source differs")
        state = self._timeline.load(claim.thread_id)
        prepared = self._prepared_expression(claim.thread_id)
        if (state.phase != "expression_claimed" or state.status != "active"
                or state.revision != claim.revision or state.retry_count != claim.retry_count
                or state.operation_id != claim.operation_id
                or prepared["source_event_id"] != claim.source_event_id
                or prepared["expression"] != claim.text or prepared["urgency"] != claim.urgency):
            raise CheckpointConflict("private expression rejection claim differs")
        self._timeline.transition(thread_id=claim.thread_id,
            expected_revision=claim.revision, operation_id=claim.operation_id,
            checkpoint_id=f"{claim.thread_id}:expression-expired",
            phase="expression_expired", status="completed",
            event_type="PROACTIVE_EXPRESSION_EXPIRED", occurred_at=now,
            data={"reason": "private contact guard rejected before transport",
                "source_event_id": claim.source_event_id,
                "provider_dispatched": False,
                "failure_type": type(error).__name__})

    def native_capabilities(self) -> tuple[str, ...]:
        """Expose the current owner mandate, never capability guesses from memory."""
        if self._initiative_authorizer is None:
            return ()
        try:
            policy, _ = self._initiative_authorizer()
            return tuple(sorted({cap["action_name"] for cap in policy["capabilities"]}
                | set(policy.get("digital_work", {}).get("capability_ids", ()))))
        except Exception:
            return ()  # Missing or revoked mandate is not execution authority.

    def retain(self, event: SensoryEvent) -> str:
        thread_id = f"sensory:{event.source_event_id}"
        data: dict[str, JsonValue] = {
            "event_type": event.event_type,
            "payload": event.payload,
            "source": event.source,
            "source_event_id": event.source_event_id,
        }
        try:
            self._timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"checkpoint:{event.source_event_id}:observed",
                occurred_at=event.occurred_at,
                data=data,
                event_type="SENSORY_EVENT_OBSERVED",
                phase="sensory_observed",
                status="completed",
                operation_id=event.source_event_id,
            )
            return "retained"
        except CheckpointConflict:
            events = self._timeline.events(thread_id)
            durable = events[0].payload.get("data") if events else None
            if durable != data:
                raise RuntimeError("sensory event identity collision") from None
            return "already_retained"

    def claim_next(
        self, *, now: datetime, include_waiting: bool = True
    ) -> SensoryDecisionClaim | None:
        if not self._context_reviews_only:
            self._restore_group_completions(now=now)
            self._restore_cost_waits(now=now, admission_open=include_waiting)
        states = self._timeline.list_checkpoints(
            thread_prefix=self._decision_prefix,
            phases=("sensory_observed", "will_claimed", "will_model_started", "will_revalidated", "will_preparation_failed") + (
                ("will_waiting_admission",) if include_waiting else ()
            ),
            statuses=("completed", "active", "failed") + (
                ("waiting_for_proof",) if include_waiting else ()
            ),
            updated_before=now,
            limit=64,
        )
        for state in reversed(states):
            if state.phase in {"will_claimed", "will_model_started"} and state.status == "active":
                if state.deadline is None or state.deadline > now:
                    continue
                history = self._timeline.events(state.thread_id)
                last_data = history[-1].payload.get("data", {}) if history else {}
                if (state.phase == "will_model_started"
                        or not isinstance(last_data, dict)
                        or last_data.get("model_dispatch_started") is not False):
                    # Old claims had no pre-model marker either. Absence of a
                    # durable response is not evidence that no call occurred.
                    event = self._event_from_thread(state.thread_id, latest=True)
                    try:
                        self.fail(SensoryDecisionClaim(
                            event, state.thread_id, state.operation_id or event.source_event_id,
                            state.revision, state.retry_count,
                        ), AutonomousUsageUncertain("model lease expired"), now=now)
                    except CheckpointConflict:
                        pass
                    continue
                state = self._timeline.record_recovery_failure(
                    thread_id=state.thread_id,
                    expected_revision=state.revision,
                    checkpoint_id=f"{state.thread_id}:will-recovery:{state.retry_count + 1}",
                    operation_id=state.operation_id,
                    error_text="sensory will evaluation lease expired",
                    occurred_at=now,
                )
                if state.status == "needs_help":
                    continue
            if state.status == "failed" and state.retry_count >= 3:
                continue
            event = self._event_from_thread(state.thread_id, latest=True)
            try:
                if self.expire_stale_household_observation(SensoryDecisionClaim(
                    event, state.thread_id, state.operation_id or event.source_event_id,
                    state.revision, state.retry_count), now=now):
                    continue
            except CheckpointConflict:
                continue
            if (state.phase == "will_waiting_admission" and not self._context_reviews_only) or self._requires_revalidation(event, now=now):
                # Permission to use the model says nothing about whether the
                # observation is still relevant. Keep recovery separate from a
                # fresh decision, including after a process restart.
                try:
                    self._require_revalidation(
                        SensoryDecisionClaim(
                            event, state.thread_id,
                            state.operation_id or event.source_event_id,
                            state.revision, state.retry_count,
                        ),
                        now=now,
                    )
                except CheckpointConflict:
                    pass
                continue
            try:
                return self._claim_decision(state, event, now=now)
            except CheckpointConflict:
                continue
        return None

    def _claim_decision(
        self, state: CheckpointState, event: SensoryEvent, *, now: datetime,
    ) -> SensoryDecisionClaim:
        claimed = self._timeline.transition(
            thread_id=state.thread_id, expected_revision=state.revision,
            checkpoint_id=f"{state.thread_id}:will-claimed:{state.revision + 1}",
            operation_id=state.operation_id, phase="will_claimed", status="active",
            event_type=("WILL_EVALUATION_CLAIMED" if state.phase == "sensory_observed"
                        else "WILL_EVALUATION_RECLAIMED"),
            occurred_at=now, deadline=now + timedelta(seconds=self._decision_lease_seconds),
            data={"source_event_id": event.source_event_id, "shadow_mode": True,
                  "model_dispatch_started": False},
            retry_count=state.retry_count, last_error_fingerprint=state.last_error_fingerprint,
        )
        return SensoryDecisionClaim(
            event, state.thread_id, state.operation_id or event.source_event_id,
            claimed.revision, claimed.retry_count,
        )

    def mark_model_started(
        self, claim: SensoryDecisionClaim, *, now: datetime,
    ) -> SensoryDecisionClaim | None:
        state = self._timeline.load(claim.thread_id)
        if (state.phase != "will_claimed" or state.status != "active"
                or state.revision != claim.revision
                or state.deadline is None or state.deadline <= now):
            return None
        try:
            transition = dict(
                thread_id=claim.thread_id, expected_revision=claim.revision,
                checkpoint_id=f"{claim.thread_id}:model-started:{claim.revision + 1}",
                operation_id=claim.operation_id, phase="will_model_started", status="active",
                event_type="WILL_MODEL_STARTED", occurred_at=now,
                deadline=now + timedelta(seconds=self._decision_lease_seconds),
                data={"source_event_id": claim.event.source_event_id,
                      "meaning": "model_adapter_may_dispatch_outcome_not_yet_durable"},
                retry_count=claim.retry_count,
                last_error_fingerprint=state.last_error_fingerprint,
            )
            if self._household_binding is None:
                started = self._timeline.transition(**transition)
            else:
                authority = self._household_recovery_authority()
                if authority is not None:
                    transition["data"].update({"household_recovery_contract": "HouseholdProspectiveRecovery/v1",
                                               "owner_mandate_sha256": authority})
                scope = self._timeline._scope_value
                with self._timeline._engine.begin() as connection:
                    self._timeline._scope(connection)
                    connection.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                        {"key": "sensory:household-initiative:"})
                    blocked = self._household_window_active(connection, now=now,
                        excluding_thread=claim.thread_id,
                        allow_prospective=claim.event.event_type == "household_observation_review")
                    recovery_blocked, predecessor = self._household_recovery_state(
                        connection, excluding_thread=claim.thread_id)
                    blocked = blocked or recovery_blocked
                    if predecessor is not None:
                        old_source = self._event_from_thread(predecessor["thread_id"])
                        blocked = blocked or (authority != predecessor["owner_mandate_sha256"]
                            or now - claim.event.occurred_at > self._observation_freshness
                            or claim.event.occurred_at > now
                            or claim.event.occurred_at <= datetime.fromisoformat(predecessor["failed_at"])
                            or not self._matches_household_event(claim.event)
                            or not self._household_original_ids(claim.event).isdisjoint(
                                self._household_original_ids(old_source)))
                        if not blocked:
                            transition["data"]["recovery_predecessor"] = predecessor
                    if blocked:
                        transition_timeline_thread(connection, scope, thread_id=claim.thread_id,
                            expected_revision=claim.revision,
                            checkpoint_id=f"{claim.thread_id}:window-pending:{claim.revision + 1}",
                            operation_id=claim.operation_id, phase="will_waiting_admission", status="waiting_for_proof",
                            event_type="WILL_DISPATCH_DEFERRED", occurred_at=now,
                            data={"reason": "observation_window_active", "source_event_id": claim.event.source_event_id,
                                  "provider_dispatched": False, "model_dispatch_started": False},
                            retry_count=claim.retry_count, last_error_fingerprint=state.last_error_fingerprint)
                        return None
                    started = transition_timeline_thread(connection, scope, **transition)
        except CheckpointConflict:
            return None
        return SensoryDecisionClaim(
            claim.event, claim.thread_id, claim.operation_id, started.revision, started.retry_count,
        )

    def claim_revalidated(
        self, claim: SensoryDecisionClaim, *, now: datetime,
    ) -> SensoryDecisionClaim | None:
        state = self._timeline.load(claim.thread_id)
        if (state.phase != "will_revalidated" or state.status != "completed"
                or state.revision != claim.revision + 1):
            return None
        event = self._event_from_thread(state.thread_id, latest=True)
        if self._requires_revalidation(event, now=now):
            return None
        try:
            return self._claim_decision(state, event, now=now)
        except CheckpointConflict:
            return None

    def _requires_revalidation(self, event: SensoryEvent, *, now: datetime) -> bool:
        if self._household_binding is not None:
            if not self._matches_household_event(event):
                raise ValueError("household review source differs")
            return False
        if self._context_reviews_only:
            if event.source != "initiative-review" or event.event_type != "private_opportunity_review":
                raise ValueError("private review source differs")
            return False  # It claims no external state; memory is recalled at evaluation time.
        return (
            now - event.occurred_at > self._observation_freshness
            or (self._recovery_started_at is not None
                and event.occurred_at < self._recovery_started_at)
        )

    def claim_next_revalidation(self, *, now: datetime) -> SensoryDecisionClaim | None:
        grouped = self._group_waiting_history(now=now)
        states = [self._timeline.load(grouped)] if grouped else self._timeline.list_checkpoints(
            thread_prefix="sensory:home-assistant:",
            phases=("will_waiting_revalidation", "will_revalidation_claimed"),
            statuses=("waiting_for_proof", "active", "failed"),
            updated_before=now, limit=64, oldest_first=True,
        )
        # New arrivals must not permanently hide older recovery work outside
        # the bounded page. Fresh observations keep their separate selection.
        for state in states:
            if state.status == "active":
                if state.deadline is None or state.deadline > now:
                    continue
                try:
                    state = self._timeline.record_recovery_failure(
                        thread_id=state.thread_id, expected_revision=state.revision,
                        checkpoint_id=f"{state.thread_id}:revalidation-expired:{state.revision + 1}",
                        operation_id=state.operation_id,
                        error_text="sensory source read lease expired", occurred_at=now,
                    )
                except CheckpointConflict:
                    continue
                if state.status == "needs_help":
                    continue
            original = self._event_from_thread(state.thread_id)
            try:
                claimed = self._timeline.transition(
                    thread_id=state.thread_id, expected_revision=state.revision,
                    checkpoint_id=f"{state.thread_id}:revalidation-claimed:{state.revision + 1}",
                    operation_id=state.operation_id, phase="will_revalidation_claimed",
                    status="active", event_type="SENSORY_REVALIDATION_CLAIMED",
                    occurred_at=now, deadline=now + timedelta(seconds=self._decision_lease_seconds),
                    data={"source_event_id": original.source_event_id},
                    retry_count=state.retry_count, last_error_fingerprint=state.last_error_fingerprint,
                )
            except CheckpointConflict:
                continue
            return SensoryDecisionClaim(
                original, state.thread_id, state.operation_id or original.source_event_id,
                claimed.revision, claimed.retry_count,
            )
        return None

    def _group_waiting_history(self, *, now: datetime) -> str | None:
        """Assign bounded same-source history to one durable decision owner.

        No observation is deleted or judged here. The ordinary revalidation,
        model-start fence and delivery loop handle the resulting group thread.
        """
        if self._historical_group_size == 1:
            return None
        scope = self._timeline._scope_value
        checkpoints, events = operational_checkpoints, operational_events
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            query = sa.select(
                checkpoints.c.thread_id, checkpoints.c.revision, checkpoints.c.operation_id,
                checkpoints.c.retry_count, events.c.payload, events.c.payload_sha256,
                events.c.occurred_at,
            ).join(events, sa.and_(
                events.c.tenant_id == checkpoints.c.tenant_id,
                events.c.installation_id == checkpoints.c.installation_id,
                events.c.thread_id == checkpoints.c.thread_id, events.c.sequence == 1,
            )).where(
                checkpoints.c.tenant_id == scope.tenant_id,
                checkpoints.c.installation_id == scope.installation_id,
                checkpoints.c.phase == "will_waiting_revalidation",
                checkpoints.c.status == "waiting_for_proof",
                checkpoints.c.updated_at <= now,
                events.c.event_type == "SENSORY_EVENT_OBSERVED",
                events.c.payload["data"]["event_type"].astext == "state_changed",
                events.c.occurred_at < now - self._observation_freshness,
            ).order_by(events.c.occurred_at, checkpoints.c.thread_id)
            seed = connection.execute(query.limit(1).with_for_update(
                of=checkpoints, skip_locked=True,
            )).mappings().first()
            if seed is None:
                return None
            original = seed["payload"]["data"]
            entity = original["payload"].get("entity_id")
            if not isinstance(entity, str) or not entity:
                return None
            rows = connection.execute(query.where(
                events.c.payload["data"]["source"].astext == original["source"],
                events.c.payload["data"]["payload"]["entity_id"].astext == entity,
            ).limit(self._historical_group_size).with_for_update(
                of=checkpoints, skip_locked=True,
            )).mappings().all()
            selected, members = [], []
            for row in rows:
                if canonical_sha256(row["payload"]) != bytes(row["payload_sha256"]).hex():
                    raise RuntimeError("historical observation hash differs")
                member = {**row["payload"]["data"], "occurred_at": row["occurred_at"].isoformat()}
                # Bound context without dropping fields or truncating history.
                if len(canonical_json_bytes([*members, member])) > 6144:
                    break
                selected.append(row)
                members.append(member)
            if len(members) < 2:
                return None
            digest = canonical_sha256({"tenant": str(scope.tenant_id),
                "installation": str(scope.installation_id), "members": members})
            source_id = f"home-assistant:history:{digest}"
            thread = f"sensory:{source_id}"
            insert_initial_timeline_thread(
                connection, scope, thread_id=thread, checkpoint_id=f"{thread}:grouped",
                operation_id=source_id, occurred_at=now, phase="will_waiting_revalidation",
                status="waiting_for_proof", event_type="SENSORY_EVENT_OBSERVED",
                data={"source": original["source"], "source_event_id": source_id,
                      "event_type": "historical_observation_batch",
                      "payload": {"entity_id": entity, "historical_observations": members}},
            )
            for row in selected:
                transition_timeline_thread(
                    connection, scope, thread_id=row["thread_id"], expected_revision=row["revision"],
                    checkpoint_id=f"{row['thread_id']}:grouped:{row['revision'] + 1}",
                    operation_id=row["operation_id"], occurred_at=now,
                    phase="will_grouped", status="waiting_for_proof",
                    event_type="SENSORY_EVENT_GROUPED", data={"group_thread_id": thread},
                    retry_count=row["retry_count"],
                )
            return thread

    def complete_revalidation(
        self, claim: SensoryDecisionClaim, event: SensoryEvent, *, now: datetime
    ) -> None:
        if (event.source != claim.event.source
                or event.source_event_id != claim.event.source_event_id
                or event.event_type != "observation_revalidated" or event.occurred_at > now):
            raise ValueError("revalidated observation identity or timestamp differs")
        state = self._timeline.load(claim.thread_id)
        if (state.phase != "will_revalidation_claimed" or state.status != "active"
                or state.revision != claim.revision
                or state.deadline is None or state.deadline <= now):
            raise CheckpointConflict("sensory revalidation claim is stale")
        if event.occurred_at < state.updated_at:
            raise ValueError("revalidated observation predates its source claim")
        self._timeline.transition(
            thread_id=claim.thread_id, expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:revalidated:{claim.revision + 1}",
            operation_id=claim.operation_id, phase="will_revalidated", status="completed",
            event_type="SENSORY_EVENT_REVALIDATED", occurred_at=now,
            data={"source": event.source, "source_event_id": event.source_event_id,
                  "event_type": event.event_type, "payload": event.payload},
            retry_count=claim.retry_count, last_error_fingerprint=None,
        )

    def _restore_cost_waits(self, *, now: datetime, admission_open: bool) -> None:
        """Reclassify proven pre-dispatch legacy failures without executing work.

        Preserve the original event, all failed attempts and their retry count;
        never touch expression/delivery recovery. When admission has reopened,
        require current relevance evidence rather than replay the observation.
        A history containing any other failure or effect is not auto-repaired.
        """
        states = self._timeline.list_checkpoints(
            thread_prefix="sensory:home-assistant:",
            phases=("will_claimed",),
            statuses=("failed", "needs_help"),
            updated_before=now,
            last_error_fingerprint=_LEGACY_COST_BLOCK_FINGERPRINT,
            limit=64,
        )
        for candidate in states:
            state = self._timeline.load(candidate.thread_id)
            if state != candidate:
                continue
            events = self._timeline.events(state.thread_id)
            if not events or events[0].event_type != "SENSORY_EVENT_OBSERVED":
                continue
            safe_history = True
            for event in events[1:]:
                if event.event_type in {"WILL_EVALUATION_CLAIMED", "WILL_EVALUATION_RECLAIMED"}:
                    continue
                data = event.payload.get("data")
                if (event.event_type not in {"RECOVERY_FAILED", "RECOVERY_NEEDS_HELP"}
                        or not isinstance(data, dict)
                        or data.get("error_fingerprint") != _LEGACY_COST_BLOCK_FINGERPRINT):
                    safe_history = False
                    break
            if not safe_history:
                continue
            original = self._event_from_thread(state.thread_id)
            claim = SensoryDecisionClaim(
                original, state.thread_id, state.operation_id or original.source_event_id,
                state.revision, state.retry_count,
            )
            try:
                if admission_open:
                    self._require_revalidation(claim, now=now)
                else:
                    self.wait_for_admission(claim, "unverified_model_cost", now=now)
            except CheckpointConflict:
                # Another worker won; do not create a replacement attempt.
                continue

    def _require_revalidation(self, claim: SensoryDecisionClaim, *, now: datetime) -> None:
        self._timeline.transition(
            thread_id=claim.thread_id,
            expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:will-revalidation:{claim.revision + 1}",
            operation_id=claim.operation_id,
            phase="will_waiting_revalidation",
            status="waiting_for_proof",
            event_type="WILL_REVALIDATION_REQUIRED",
            occurred_at=now,
            data={
                "reason": "historical_observation_requires_current_relevance",
                "source_event_id": claim.event.source_event_id,
            },
            retry_count=claim.retry_count,
            last_error_fingerprint=None,
        )

    def wait_for_admission(
        self, claim: SensoryDecisionClaim, reason: AutonomousAdmissionBlocker,
        *, now: datetime,
    ) -> None:
        if reason != "unverified_model_cost":
            raise ValueError("autonomous admission blocker is invalid")
        self._timeline.transition(
            thread_id=claim.thread_id,
            expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:will-waiting:{claim.revision + 1}",
            operation_id=claim.operation_id,
            phase="will_waiting_admission",
            status="waiting_for_proof",
            event_type="WILL_ADMISSION_BLOCKED",
            occurred_at=now,
            data={"reason": reason, "source_event_id": claim.event.source_event_id},
            retry_count=claim.retry_count,
            last_error_fingerprint=None,
        )

    def expire_stale_household_observation(self, claim: SensoryDecisionClaim, *, now: datetime) -> bool:
        """Expire a known pre-provider external signal rather than replay stale state."""
        if self._household_binding is None or claim.event.event_type != "household_observation_review":
            return False
        if not self._matches_household_event(claim.event):
            raise ValueError("household observation binding differs")
        if timedelta(0) <= now - claim.event.occurred_at <= self._observation_freshness:
            return False
        state = self._timeline.load(claim.thread_id)
        if (not claim.thread_id.startswith(self._decision_prefix)
                or state.phase not in {"sensory_observed", "will_waiting_admission", "will_claimed", "will_model_started"}
                or state.status not in {"completed", "waiting_for_proof", "active"}
                or state.revision != claim.revision or state.operation_id != claim.operation_id
                or self._event_from_thread(claim.thread_id, latest=True) != claim.event):
            raise CheckpointConflict("stale observation claim is no longer current")
        self._timeline.transition(thread_id=claim.thread_id, expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:observation-expired:{claim.revision + 1}",
            operation_id=claim.operation_id, phase="will_observation_expired", status="completed",
            event_type="WILL_OBSERVATION_EXPIRED", occurred_at=now,
            data={"reason": "household_observation_not_current", "source_event_id": claim.event.source_event_id,
                  "provider_dispatched": False, "replayed": False},
            retry_count=claim.retry_count, last_error_fingerprint=state.last_error_fingerprint)
        return True

    def defer_before_dispatch(
        self, claim: SensoryDecisionClaim, *, reason: str, now: datetime,
    ) -> None:
        """Record a host-proven pre-provider deferral, never recover unknown usage."""
        if reason not in {"foreground_active", "model_access_unavailable"}:
            raise ValueError("pre-dispatch deferral reason is invalid")
        state = self._timeline.load(claim.thread_id)
        if (not claim.thread_id.startswith(self._decision_prefix)
                or state.phase != "will_model_started" or state.status != "active"
                or state.revision != claim.revision or state.operation_id != claim.operation_id
                or state.deadline is None or state.deadline <= now
                or self._event_from_thread(claim.thread_id, latest=True) != claim.event):
            raise CheckpointConflict("pre-dispatch claim is no longer current")
        self._timeline.transition(
            thread_id=claim.thread_id, expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:dispatch-deferred:{claim.revision + 1}",
            operation_id=claim.operation_id, phase="will_waiting_admission",
            status="waiting_for_proof", event_type="WILL_DISPATCH_DEFERRED", occurred_at=now,
            data={"reason": reason, "source_event_id": claim.event.source_event_id,
                  "provider_dispatched": False, "model_dispatch_started": False},
            retry_count=claim.retry_count,
            last_error_fingerprint=state.last_error_fingerprint,
        )

    def complete(
        self,
        claim: SensoryDecisionClaim,
        decision: FreeWillDecision,
        *,
        now: datetime,
    ) -> None:
        if decision.feedback_application is not None or claim.event.payload.get("feedback_source") is not None:
            if not self._context_reviews_only or self._household_binding is not None:
                raise ValueError("private feedback cannot enter a shared decision")
            self._initiative_authorizer()
        if decision.memory_search_context is not None and (not self._context_reviews_only
                or self._household_binding is not None or claim.event.source != "initiative-review"):
            raise ValueError("private memory search context cannot enter a shared decision")
        if self._household_binding is not None:
            if not self._matches_household_event(claim.event):
                raise ValueError("household initiative decision audience differs")
            self._initiative_authorizer()
        private_contact = None
        if (self._context_reviews_only and self._household_binding is None
                and claim.event.payload.get("review_cause") != "private_draft_opportunity"
                and decision.disposition == "respond" and self.private_contact_allowed()):
            _, digest = self._private_contact_authority()
            original = self._event_from_thread(claim.thread_id)
            if (claim.event != original or original.source != "initiative-review"
                    or original.event_type != "private_opportunity_review"
                    or claim.thread_id != "sensory:" + original.source_event_id):
                raise ValueError("private expression decision source differs")
            private_contact = {"owner_principal_id": self._initiative_principal_id,
                "mandate_sha256": digest,
                "source_sha256": self._private_expression_source_sha256(original)}
        requested = decision.disposition
        if (self._context_reviews_only and self._household_binding is None
                and decision.disposition == "respond" and private_contact is None):
            decision = FreeWillDecision("silence", decision.reason, 0, decision.provider,
                usage=decision.usage, initiative=decision.initiative,
                source_context_sha256=decision.source_context_sha256,
                next_attention=decision.next_attention,
                memory_search_context=decision.memory_search_context,
                feedback_application=decision.feedback_application)
        if decision.disposition == "respond" and self._cooldown_applies(
            claim, decision, now=now
        ):
            decision = FreeWillDecision(
                "silence",
                "Een recente proactieve melding dekt deze gebeurtenis; cooldown actief.",
                0,
                "eva:proactive-cooldown",
                usage=decision.usage,
                initiative=decision.initiative,
                source_context_sha256=decision.source_context_sha256,
                next_attention=decision.next_attention,
                memory_search_context=decision.memory_search_context,
                feedback_application=decision.feedback_application,
            )
        from eva.adapters.postgres.initiative_attention import attention_fields
        # A silent draft can prompt contact through its checked result only.
        # A second timer here could outlive both the plan and an owner stop.
        silent_draft = claim.event.payload.get("review_cause") == "private_draft_opportunity"
        attention = (attention_fields(decision.next_attention, now=now)
                     if self._context_reviews_only and not silent_draft else {})
        if claim.event.payload.get("review_cause") in ("recent_private_exchange", "private_family_moment"):
            # Never grant an exchange the broader attention/work route. Keep only
            # the timestamp, not model prose, and never schedule from a delivery.
            choice = decision.next_attention
            attention = {}
            if (choice is not None and choice.at > now and choice.source_event_id is None
                    and decision.disposition == "silence" and not claim.event.payload.get("exchange_revisit")):
                family = claim.event.payload.get("private_family_source")
                if family is None:
                    attention = {"exchange_revisit_at": choice.to_payload()["at"]}
                elif isinstance(family, dict) and (until := family.get("until")) and isinstance(until, str) and choice.to_payload()["at"] < until:
                    attention = {"exchange_revisit_at": choice.to_payload()["at"], "family_revisit_sha256": self._family_timing_key(family)}
        lineage = decision.household_procedure_lineage
        if lineage is not None:
            retained = lineage.payload()
            context, configuration = retained['context'], retained['configuration']
            if (self._household_binding is None or not self._matches_household_event(claim.event)
                    or configuration['config'].get('household_binding') != self._household_binding.to_payload()
                    or configuration['config'].get('source_principal_id') != self._initiative_principal_id
                    or canonical_sha256(context) != decision.source_context_sha256
                    or context['binding_sha256'] != decision.expression_guard_sha256
                    or context['expires_at_epoch'] != decision.expression_expires_at_epoch):
                raise ValueError('retained household procedure decision binding differs')
            parent = claim.event.payload['observation']
            observation = context['observation']
            if parent['event_type'] == 'household_observation_batch':
                if (context.get('parent_observation_sha256') != canonical_sha256(parent)
                        or context.get('selected_observation_sha256') != canonical_sha256(observation)
                        or observation not in parent['payload']['observations']):
                    raise ValueError('retained household batch origin differs')
            elif observation != parent:
                raise ValueError('retained household origin differs')
        expression_pending = decision.disposition == "respond"
        sensory_key = (
            None
            if self._context_reviews_only or self._household_binding is not None
            else passive_sensory_state_key(claim.event)
        )
        if (
            sensory_key is not None
            and decision.disposition == "silence"
            and decision.provider != "eva:proactive-cooldown"
        ):
            self._recent_sensory_silences[sensory_key[0]] = (sensory_key[1], now)
            while len(self._recent_sensory_silences) > 256:
                self._recent_sensory_silences.pop(next(iter(self._recent_sensory_silences)))
        transition = dict(
            thread_id=claim.thread_id,
            expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:will-decided:{claim.revision + 1}",
            operation_id=claim.operation_id,
            phase="expression_pending" if expression_pending else "will_decided",
            status="completed",
            event_type=(
                "PROACTIVE_EXPRESSION_PREPARED"
                if expression_pending
                else "WILL_DECIDED"
            ),
            occurred_at=now,
            data={
                "disposition": decision.disposition,
                "entity_id": _observation_entity_id(claim.event),
                "entity_ids": sorted(_observation_entity_ids(claim.event)),
                **({"state_digest": sensory_key[1]} if sensory_key is not None else {}),
                "expression": decision.expression,
                "provider": decision.provider,
                "reason": decision.reason,
                "shadow_mode": True,
                **({"household_procedure_lineage": lineage.payload()}
                   if lineage is not None and expression_pending else {}),
                **({"feedback_application": decision.feedback_application}
                   if decision.feedback_application is not None else {}),
                **({"private_contact": private_contact} if private_contact is not None else {}),
                **attention,
                **({"source_context_sha256": decision.source_context_sha256}
                   if decision.source_context_sha256 is not None else {}),
                **({"memory_search_context": decision.memory_search_context}
                   if decision.memory_search_context is not None else {}),
                **({"expression_guard_sha256": decision.expression_guard_sha256}
                   if decision.expression_guard_sha256 is not None else {}),
                **({"expression_expires_at_epoch": decision.expression_expires_at_epoch}
                   if decision.expression_expires_at_epoch is not None else {}),
                "source_event_id": claim.event.source_event_id,
                "urgency": decision.urgency,
                "usage": None if decision.usage is None else asdict(decision.usage),
            },
            retry_count=0,
            last_error_fingerprint=None,
        )
        if self._household_binding is not None:
            transition["data"]["household_binding"] = self._household_binding.to_payload()
        # Only the single private consumer reads this after successful completion.
        # Its worker returns the original model disposition, before policy checks.
        if self.private_followups_only:
            if decision.provider == "eva:private-result-unavailable":
                self.private_check_outcome = "cancelled"
            elif decision.initiative is not None or decision.disposition == "respond":
                self.private_check_outcome = "decision"
            elif requested != decision.disposition:
                self.private_check_outcome = "blocked"
            else:
                self.private_check_outcome = "silence"
        original = self._event_from_thread(claim.thread_id)
        if (original.event_type != "historical_observation_batch" and decision.initiative is None
                and "next_attention" not in attention and decision.feedback_application is None
                and original.payload.get("feedback_source") is None):
            self._timeline.transition(**transition)
            return
        # Decision and member coverage commit together. Only the group can
        # prepare an expression or account usage; members never send separately.
        scope = self._timeline._scope_value
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            try:
                if original.payload.get("feedback_source") is not None:
                    self._bind_feedback_application(connection, original.payload["feedback_source"], source_only=True)
                if decision.feedback_application is not None:
                    self._bind_feedback_application(connection, decision.feedback_application)
            except ValueError as error:
                from eva.application.conversation import ConversationModelUsage
                if isinstance(decision.usage, ConversationModelUsage):
                    error.model_usage = decision.usage
                    error.validation_failure_stage = "sensory_decision"
                    error.validation_failure_code = "owner_feedback_changed_before_commit"
                raise
            if "next_attention" in attention:
                from eva.adapters.postgres.initiative_attention import assign_attention_sequence
                from eva.adapters.postgres.initiative_attention import bind_attention_source
                watch = bind_attention_source(connection, self, decision.next_attention, original, now=now)
                if watch is not None:
                    transition["data"]["next_attention"]["source_watch"] = watch
                assign_attention_sequence(connection, self, transition["data"])
            if decision.initiative is not None:
                transition["data"]["initiative"] = self._adopt_initiative(
                    connection, claim, decision, now=now)
            transition_timeline_thread(connection, scope, **transition)
            if original.event_type == "historical_observation_batch":
                self._complete_group_members(connection, original, group_thread_id=claim.thread_id,
                    decision_revision=claim.revision + 1, disposition=decision.disposition, now=now)

    def recent_private_contacts(self, *, now: datetime, limit: int = 3) -> tuple[dict[str, str], ...]:
        """Private prior contact is continuity, never a resident answer or assent."""
        if type(limit) is not int or not 1 <= limit <= 3:
            raise ValueError("private contact history limit is outside 1..3")
        if not self.private_contact_allowed():
            return ()
        result = []
        states = self._timeline.list_checkpoints(thread_prefix=self._decision_prefix,
            phases=("expression_pending", "expression_claimed", "expression_delivered"),
            statuses=("completed", "active"), updated_before=now, limit=64)
        for state in states:
            if now - state.updated_at > timedelta(days=7):
                continue
            prepared = self._prepared_expression(state.thread_id)
            event = self._event_from_thread(state.thread_id)
            binding = prepared.get("private_contact")
            if (state.thread_id != "sensory:" + event.source_event_id
                    or event.source != "initiative-review"
                    or event.event_type != "private_opportunity_review"
                    or not timedelta(0) <= now - event.occurred_at <= timedelta(days=7)
                    or prepared["source_event_id"] != event.source_event_id
                    or not isinstance(binding, dict)
                    or set(binding) != {"owner_principal_id", "mandate_sha256", "source_sha256"}
                    or binding["owner_principal_id"] != self._initiative_principal_id
                    or binding["source_sha256"] != self._private_expression_source_sha256(event)):
                raise ValueError("private contact history source differs")
            status = "prepared_not_confirmed_delivered"
            occurred_at = state.updated_at
            if state.phase == "expression_delivered":
                delivered = next((item for item in reversed(self._timeline.events(state.thread_id))
                    if item.event_type == "PROACTIVE_EXPRESSION_DELIVERED"), None)
                data = {} if delivered is None else delivered.payload.get("data", {})
                if (data.get("channel") != "telegram"
                        or data.get("source_event_id") != event.source_event_id
                        or not isinstance(data.get("provider_message_id"), str)
                        or not data["provider_message_id"].startswith("telegram:")
                        or len(data["provider_message_id"]) > 240):
                    continue
                status = "delivery_confirmed_no_answer_implied"
                occurred_at = delivered.occurred_at
            result.append({"kind": "private_contact", "title": "Earlier private contact",
                "question": str(prepared["expression"]), "expression": str(prepared["expression"]),
                "phase": state.phase, "status": status,
                "occurred_at": occurred_at.isoformat(),
                "age_seconds": str(int((now - occurred_at).total_seconds()))})
            if len(result) == limit:
                break
        return tuple(result)

    def _latest_owner_feedback(self, connection, *, now):
        """Latest recent owner response, not a backlog or an inferred satisfaction signal."""
        scope = self._timeline._scope_value
        e = operational_events.c
        adoption = operational_events.alias("feedback_adoption")
        row = connection.execute(sa.select(e.payload, e.payload_sha256,
            adoption.c.payload.label("adoption"), adoption.c.payload_sha256.label("adoption_sha"))
            .join(adoption, sa.and_(adoption.c.tenant_id == e.tenant_id,
                adoption.c.installation_id == e.installation_id, adoption.c.thread_id == e.thread_id,
                adoption.c.sequence == 1, adoption.c.event_type == "PERSONAL_INTENT_ADOPTED"))
            .where(e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                e.event_type == "PERSONAL_INITIATIVE_FEEDBACK", e.occurred_at <= now,
                e.occurred_at >= now-timedelta(hours=24),
                e.payload["data"]["owner_principal_id"].astext == self._initiative_principal_id,
                adoption.c.payload["data"]["principal_id"].astext == self._initiative_principal_id,
                adoption.c.payload["data"]["origin"].astext == "eva_initiative")
            .order_by(e.occurred_at.desc(), e.sequence.desc(), e.event_id.desc()).limit(1)).first()
        if row is None:
            return None
        if (canonical_sha256(row.payload) != bytes(row.payload_sha256).hex()
                or canonical_sha256(row.adoption) != bytes(row.adoption_sha).hex()
                or row.payload["data"].get("intent_id") != row.adoption["data"].get("intent_id")):
            raise ValueError("owner feedback trigger source differs")
        return {"intent_id": row.payload["data"]["intent_id"],
                "feedback_sha256": bytes(row.payload_sha256).hex()}

    def _bind_feedback_application(self, connection, application, *, source_only=False):
        """Serialize current feedback binding with the existing owner feedback writer."""
        from eva.application.human_understanding import validate_feedback_application
        scope = self._timeline._scope_value
        c, e = operational_checkpoints.c, operational_events.c
        thread = "intent:" + application["intent_id"]
        owner = connection.execute(sa.select(c.thread_id, e.payload, e.payload_sha256).join(operational_events,
            sa.and_(e.tenant_id == c.tenant_id, e.installation_id == c.installation_id,
                e.thread_id == c.thread_id, e.event_type == "PERSONAL_INTENT_ADOPTED"))
            .where(c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                c.thread_id == thread, e.sequence == 1,
                e.payload["data"]["origin"].astext == "eva_initiative",
                e.payload["data"]["principal_id"].astext == self._initiative_principal_id)
            .with_for_update(of=operational_checkpoints)).one_or_none()
        if (owner is None or canonical_sha256(owner.payload) != bytes(owner.payload_sha256).hex()
                or owner.payload["data"].get("intent_id") != application["intent_id"]):
            raise ValueError("feedback source is no longer available")
        row = connection.execute(sa.select(e.payload, e.payload_sha256).where(
            e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
            e.thread_id == thread, e.event_type == "PERSONAL_INITIATIVE_FEEDBACK")
            .order_by(e.sequence.desc()).limit(1)).one_or_none()
        if (row is None or canonical_sha256(row.payload) != bytes(row.payload_sha256).hex()
                or row.payload["data"].get("intent_id") != application["intent_id"]
                or row.payload["data"].get("owner_principal_id") != self._initiative_principal_id):
            raise ValueError("feedback source differs")
        if application["feedback_sha256"] != bytes(row.payload_sha256).hex():
            raise ValueError("feedback source differs")
        if source_only:
            return
        validate_feedback_application(application, source={"intent_id": application["intent_id"],
            "owner_feedback_sha256": bytes(row.payload_sha256).hex(),
            "owner_feedback": row.payload["data"].get("feedback")})

    def recent_initiatives(self) -> tuple[dict[str, JsonValue], ...]:
        """Bounded owner history and recorded results, never new execution authority."""
        if self._initiative_principal_id is None:
            return ()
        scope = self._timeline._scope_value
        c, e = operational_checkpoints.c, operational_events.c
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            rows = connection.execute(sa.select(c.phase, c.thread_id, e.payload, e.payload_sha256).join(
                operational_events, sa.and_(c.tenant_id == e.tenant_id,
                    c.installation_id == e.installation_id, c.thread_id == e.thread_id)
            ).where(c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
                e.event_type == "PERSONAL_INTENT_ADOPTED",
                e.payload["data"]["principal_id"].astext == self._initiative_principal_id,
                e.payload["data"]["origin"].astext == "eva_initiative"
            ).order_by(c.updated_at.desc()).limit(16)).all()
        if any(canonical_sha256(row.payload) != bytes(row.payload_sha256).hex() for row in rows):
            raise RuntimeError("initiative history payload hash differs")
        result = []
        completed_seen = 0
        failure_seen = False
        for row in rows:
            events = self._timeline.events(row.thread_id)
            feedback_event = next((event
                for event in reversed(events)
                if event.event_type == "PERSONAL_INITIATIVE_FEEDBACK"), None)
            feedback = None if feedback_event is None else feedback_event.payload["data"].get("feedback")
            if feedback_event is not None and canonical_sha256(feedback_event.payload) != feedback_event.payload_sha256:
                raise RuntimeError("initiative feedback hash differs")
            item = {"intent_id": row.payload["data"]["intent_id"],
                "title": row.payload["data"]["title"],
                **({"followup_source": {k: row.payload["data"]["followup_source"][k]
                    for k in ("intent_id", "content_sha256", "event_sha256")}}
                   if "followup_source" in row.payload["data"] else {}),
                "question": row.payload["data"]["next_exploration"], "phase": row.phase,
                **({"owner_feedback": feedback, "owner_feedback_sha256": feedback_event.payload_sha256,
                    "owner_feedback_at": feedback_event.occurred_at.isoformat()} if feedback else {})}
            if any(event.event_type == "PERSONAL_INITIATIVE_FOLLOWUP_STOPPED" for event in events):
                item["followup_stopped"] = True
            failure_reader = getattr(self, "_initiative_failure_context_reader", None)
            if row.phase == "initiative_blocked" and not failure_seen and failure_reader is not None:
                from eva.adapters.postgres.initiative_failure_context import unavailable_failure
                failure_seen = True
                try:
                    self._initiative_authorizer()
                    item["recorded_failure"] = failure_reader(item["intent_id"],
                        now=datetime.now(UTC).replace(microsecond=0))
                    self._initiative_authorizer()
                except Exception:
                    item["recorded_failure"] = unavailable_failure()
            if row.phase in {"completed", "release_ready", "initiative_completed"} and completed_seen < 3:
                completed_seen += 1
                artifact = next((event for event in reversed(events) if event.event_type in {
                    "PERSONAL_INITIATIVE_COMPLETED", "PERSONAL_PROTOTYPE_COMPLETED"}), None)
                if artifact is not None:
                    data = artifact.payload.get("data", {})
                    content = data.get("content")
                    intent_id = row.payload["data"].get("intent_id")
                    if (not isinstance(content, str) or not isinstance(intent_id, str)
                            or row.thread_id != "intent:" + intent_id
                            or data.get("intent_id") != intent_id
                            or hashlib.sha256(content.encode("utf-8")).hexdigest() != data.get("content_sha256")):
                        raise RuntimeError("initiative recorded result differs")
                    raw = content.encode("utf-8")
                    prefix = raw[:1200].decode("utf-8", errors="ignore")
                    item["recorded_result"] = {
                        "content": prefix, "content_sha256": data["content_sha256"],
                        "event_sha256": artifact.payload_sha256,
                        "occurred_at": artifact.occurred_at.isoformat(),
                        "classification": "recorded_result_not_live_proof",
                        "truncated": len(prefix.encode("utf-8")) < len(raw),
                        "is_execution_permission": False,
                    }
            result.append(item)
        return tuple(result)

    def _adopt_initiative(self, connection, claim, decision, *, now):
        proposal = decision.initiative
        principal = self._initiative_principal_id
        if claim.event.payload.get("review_cause") in ("recent_private_exchange", "private_family_moment"):
            return {"status": "not_admitted", "reason": "private_exchange_review_only"}
        if proposal is None or principal is None:
            return {"status": "not_admitted", "reason": "owner_scope_unavailable"}
        authority = None
        if self._initiative_authorizer is not None:
            try:
                authority = self._initiative_authorizer()
                if self.private_followups_only and not authority[0].get("digital_work"):
                    return {"status": "not_admitted", "reason": "digital_work_not_authorized"}
            except Exception:
                return {"status": "not_admitted", "reason": "initiative_mandate_unavailable"}
        from eva.adapters.postgres.initiative_adoption import adopt_private_initiative
        data = proposal.adoption(claim, principal_id=principal)
        draft = claim.event.payload.get("review_cause") == "private_draft_opportunity"
        permitted = authority is not None and "save_private_draft" in authority[0].get(
            "digital_work", {}).get("capability_ids", ())
        if draft or permitted:
            # A completion can lead to contact, never to an unbounded chain of drafts.
            if (not draft or not permitted or authority is None or not self.private_followups_only
                    or claim.event.source != "initiative-review" or not self._draft_current(claim, now)
                    or claim.event.payload["private_draft_source"]["mandate_sha256"] != authority[1]
                    or self._event_from_thread(claim.thread_id) != claim.event):
                return {"status": "not_admitted", "reason": "private_draft_source_unavailable"}
            data["draft_mandate_sha256"] = authority[1]
        return adopt_private_initiative(connection, self._timeline._scope_value, data, now=now)

    def _complete_group_members(
        self, connection: sa.Connection, original: SensoryEvent, *, group_thread_id: str,
        decision_revision: int, disposition: str, now: datetime,
    ) -> None:
        """Cover members under the already-locked root, without usage or delivery."""
        scope = self._timeline._scope_value
        for member in original.payload["historical_observations"]:
            thread = f"sensory:{member['source_event_id']}"
            row = connection.execute(sa.select(operational_checkpoints).where(
                operational_checkpoints.c.tenant_id == scope.tenant_id,
                operational_checkpoints.c.installation_id == scope.installation_id,
                operational_checkpoints.c.thread_id == thread,
            ).with_for_update()).mappings().one()
            last = connection.execute(sa.select(operational_events.c.payload,
                operational_events.c.payload_sha256).where(
                operational_events.c.tenant_id == scope.tenant_id,
                operational_events.c.installation_id == scope.installation_id,
                operational_events.c.thread_id == thread,
            ).order_by(operational_events.c.sequence.desc()).limit(1)).mappings().one()
            if canonical_sha256(last["payload"]) != bytes(last["payload_sha256"]).hex():
                raise RuntimeError("historical member hash differs")
            data = last["payload"]["data"]
            if (row["phase"] not in {"will_grouped", "will_group_decided"}
                    or data.get("group_thread_id") != group_thread_id):
                raise CheckpointConflict("historical group membership differs")
            if (row["phase"] == "will_group_decided"
                    and data.get("group_decision_revision") == decision_revision):
                continue
            transition_timeline_thread(
                connection, scope, thread_id=thread, expected_revision=row["revision"],
                checkpoint_id=f"{thread}:group-decided:{row['revision'] + 1}",
                operation_id=row["operation_id"], phase="will_group_decided", status="completed",
                event_type="WILL_GROUP_DECIDED", occurred_at=now,
                data={"group_thread_id": group_thread_id, "group_decision_revision": decision_revision,
                      "disposition": disposition, "usage_accounting": "group_only"}, retry_count=0,
            )

    def _restore_group_completions(self, *, now: datetime) -> None:
        """Reconcile roots completed by a pre-grouping version during rollback.

        Only recorded decisions can cover members. Root state/usage/delivery are
        never rewritten, and uncertain or revalidating roots are not accepted.
        """
        scope = self._timeline._scope_value
        child = operational_checkpoints.alias("group_child")
        member = operational_events.alias("group_member")
        root = operational_checkpoints.alias("group_root")
        decision = operational_events.alias("group_decision")
        newer = operational_events.alias("newer_decision")
        decision_types = ("WILL_DECIDED", "PROACTIVE_EXPRESSION_PREPARED")
        query = sa.select(root.c.thread_id, root.c.revision, decision.c.payload,
            decision.c.payload_sha256).select_from(child.join(member, sa.and_(
                child.c.tenant_id == member.c.tenant_id, child.c.installation_id == member.c.installation_id,
                child.c.thread_id == member.c.thread_id, child.c.revision == member.c.sequence,
            )).join(root, sa.and_(
                root.c.tenant_id == child.c.tenant_id, root.c.installation_id == child.c.installation_id,
                root.c.thread_id == member.c.payload["data"]["group_thread_id"].astext,
            )).join(decision, sa.and_(
                decision.c.tenant_id == root.c.tenant_id, decision.c.installation_id == root.c.installation_id,
                decision.c.thread_id == root.c.thread_id,
                decision.c.event_type.in_(decision_types),
            ))).where(
                child.c.tenant_id == scope.tenant_id, child.c.installation_id == scope.installation_id,
                child.c.phase.in_(("will_grouped", "will_group_decided")),
                root.c.phase.in_(("will_decided", "expression_pending", "expression_claimed",
                                  "expression_delivered", "expression_ambiguous")),
                root.c.updated_at <= now,
                sa.func.coalesce(member.c.payload["data"]["group_decision_revision"].astext, "")
                    != decision.c.payload["checkpoint"]["revision"].astext,
                ~sa.exists(sa.select(1).where(
                    newer.c.tenant_id == root.c.tenant_id, newer.c.installation_id == root.c.installation_id,
                    newer.c.thread_id == root.c.thread_id, newer.c.event_type.in_(decision_types),
                    newer.c.sequence > decision.c.sequence,
                )),
            ).distinct().order_by(root.c.thread_id).limit(16)
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            candidates = connection.execute(query).mappings().all()
        for candidate in candidates:
            payload = candidate["payload"]
            if canonical_sha256(payload) != bytes(candidate["payload_sha256"]).hex():
                raise RuntimeError("historical group decision hash differs")
            disposition = payload["data"].get("disposition")
            if disposition not in {"silence", "respond"}:
                raise RuntimeError("historical group decision is malformed")
            original = self._event_from_thread(candidate["thread_id"])
            if original.event_type != "historical_observation_batch":
                raise RuntimeError("historical group root is malformed")
            with self._timeline._engine.begin() as connection:
                self._timeline._scope(connection)
                revision = connection.execute(sa.select(operational_checkpoints.c.revision).where(
                    operational_checkpoints.c.tenant_id == scope.tenant_id,
                    operational_checkpoints.c.installation_id == scope.installation_id,
                    operational_checkpoints.c.thread_id == candidate["thread_id"],
                ).with_for_update()).scalar_one()
                if revision != candidate["revision"]:
                    continue  # Root advanced after inspection; retry the read later.
                self._complete_group_members(connection, original,
                    group_thread_id=candidate["thread_id"],
                    decision_revision=payload["checkpoint"]["revision"], disposition=disposition, now=now)

    def claim_next_expression(
        self, *, now: datetime
    ) -> ProactiveExpressionClaim | None:
        states = self._timeline.list_checkpoints(
            thread_prefix=self._decision_prefix,
            phases=("expression_pending", "expression_claimed"),
            statuses=("completed", "active", "failed"),
            updated_before=now,
            limit=64,
        )
        for state in reversed(states):
            if state.phase == "expression_claimed" and state.status == "active":
                if state.deadline is None or state.deadline > now:
                    continue
                fingerprint = hashlib.sha256(
                    b"proactive expression acceptance is ambiguous"
                ).hexdigest()
                try:
                    self._timeline.transition(
                        thread_id=state.thread_id,
                        expected_revision=state.revision,
                        checkpoint_id=f"{state.thread_id}:expression-ambiguous",
                        operation_id=state.operation_id,
                        phase="expression_ambiguous",
                        status="needs_help",
                        event_type="PROACTIVE_EXPRESSION_AMBIGUOUS",
                        occurred_at=now,
                        data={
                            "reason": (
                                "transport acceptance cannot be proven after "
                                "claim expiry"
                            )
                        },
                        retry_count=3,
                        last_error_fingerprint=fingerprint,
                    )
                except CheckpointConflict:
                    pass
                continue
            if state.status == "failed" and state.retry_count >= 3:
                continue
            if self._context_reviews_only and self._household_binding is None:
                try:
                    self._validate_private_expression(state.thread_id,
                        self._prepared_expression(state.thread_id), now=now)
                except Exception:
                    try:
                        self._timeline.transition(thread_id=state.thread_id,
                            expected_revision=state.revision,
                            checkpoint_id=f"{state.thread_id}:expression-expired",
                            operation_id=state.operation_id, phase="expression_expired",
                            status="completed", event_type="PROACTIVE_EXPRESSION_EXPIRED",
                            occurred_at=now, data={"reason": "private contact no longer available"})
                    except CheckpointConflict:
                        pass
                    continue
            if self._household_binding is not None:
                self._validate_household_expression(state.thread_id, self._household_binding.to_payload())
                event = self._event_from_thread(state.thread_id)
                if (now - event.occurred_at > timedelta(minutes=15)
                        or now.timestamp() >= self._prepared_expression(state.thread_id).get("expression_expires_at_epoch", float("inf"))):
                    try:
                        self._timeline.transition(thread_id=state.thread_id,
                            expected_revision=state.revision,
                            checkpoint_id=f"{state.thread_id}:expression-expired",
                            operation_id=state.operation_id, phase="expression_expired",
                            status="completed", event_type="PROACTIVE_EXPRESSION_EXPIRED",
                            occurred_at=now, data={"reason": "household opportunity expired"})
                    except CheckpointConflict:
                        pass
                    continue
            prepared = self._prepared_expression(state.thread_id)
            event = self._event_from_thread(state.thread_id, latest=True)
            if self._requires_revalidation(event, now=now):
                try:
                    self._require_revalidation(
                        SensoryDecisionClaim(
                            event, state.thread_id, state.operation_id or event.source_event_id,
                            state.revision, state.retry_count,
                        ), now=now,
                    )
                except CheckpointConflict:
                    pass
                continue
            try:
                claimed = self._timeline.transition(
                    thread_id=state.thread_id,
                    expected_revision=state.revision,
                    checkpoint_id=(
                        f"{state.thread_id}:expression-claimed:{state.revision + 1}"
                    ),
                    operation_id=state.operation_id,
                    phase="expression_claimed",
                    status="active",
                    event_type="PROACTIVE_EXPRESSION_CLAIMED",
                    occurred_at=now,
                    deadline=now + timedelta(seconds=self._decision_lease_seconds),
                    data={
                        "source_event_id": prepared["source_event_id"],
                        "urgency": prepared["urgency"],
                    },
                    retry_count=state.retry_count,
                    last_error_fingerprint=state.last_error_fingerprint,
                )
            except CheckpointConflict:
                continue
            return ProactiveExpressionClaim(
                state.thread_id,
                state.operation_id or str(prepared["source_event_id"]),
                claimed.revision,
                claimed.retry_count,
                str(prepared["source_event_id"]),
                str(prepared["expression"]),
                int(prepared["urgency"]),
            )
        return None

    def household_notifications_since(self, since: datetime) -> int:
        if self._household_binding is None:
            raise ValueError("household notification count requires shared storage")
        scope = self._timeline._scope_value
        e = operational_events.c
        with self._timeline._engine.begin() as connection:
            self._timeline._scope(connection)
            return connection.scalar(sa.select(sa.func.count()).select_from(operational_events).where(
                e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                e.thread_id.startswith("sensory:household-initiative:"),
                e.event_type == "PROACTIVE_EXPRESSION_OFFERED", e.occurred_at >= since))

    def _validate_household_expression(self, thread_id, binding):
        if (self._household_binding is None
                or binding != self._household_binding.to_payload()
                or not thread_id.startswith(self._decision_prefix)):
            raise ValueError("household expression storage audience differs")
        self._initiative_authorizer()
        event = self._event_from_thread(thread_id)
        if not self._matches_household_event(event):
            raise ValueError("household expression origin differs")
        history = self._timeline.events(thread_id)
        prepared = next((item.payload.get("data", {}) for item in reversed(history)
                         if item.event_type == "PROACTIVE_EXPRESSION_PREPARED"), {})
        if prepared.get("household_binding") != binding:
            raise ValueError("household expression preparation audience differs")

    def claim_next_household_expression(self, *, binding, now):
        if self._household_binding is None or binding != self._household_binding.to_payload():
            raise ValueError("household expression binding differs")
        self._initiative_authorizer()
        return self.claim_next_expression(now=now)

    def household_expression_requires_guard(self, claim):
        return self._prepared_expression(claim.thread_id).get("expression_guard_sha256") is not None

    def authorize_household_expression(self, claim, *, binding, now):
        self._validate_household_expression(claim.thread_id, binding)
        state = self._timeline.load(claim.thread_id)
        prepared = self._prepared_expression(claim.thread_id)
        event = self._event_from_thread(claim.thread_id)
        if (state.phase != "expression_claimed" or state.status != "active"
                or state.revision != claim.revision or state.deadline is None
                or state.deadline <= now or now - event.occurred_at > timedelta(minutes=15)
                or now.timestamp() >= prepared.get("expression_expires_at_epoch", float("inf"))
                or prepared["source_event_id"] != claim.source_event_id
                or prepared["expression"] != claim.text):
            raise CheckpointConflict("household expression claim is stale or differs")

    def acknowledge_household_expression(self, claim, *, binding, disposition,
                                         provider_message_id, now):
        if disposition not in {"offered", "interrupted"}:
            raise ValueError("household expression receipt disposition is invalid")
        # A receipt records the attempted delivery even when authority expired afterwards.
        if self._household_binding is None or binding != self._household_binding.to_payload():
            raise ValueError("household expression receipt binding differs")
        if not claim.thread_id.startswith(self._decision_prefix):
            raise ValueError("household expression receipt origin differs")
        if disposition == "offered" and (not isinstance(provider_message_id, str)
                or not provider_message_id.strip() or len(provider_message_id) > 240):
            raise ValueError("household expression receipt is invalid")
        self._timeline.transition(thread_id=claim.thread_id,
            expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:expression-{disposition}",
            operation_id=claim.operation_id, phase="expression_" + disposition,
            status="completed", event_type="PROACTIVE_EXPRESSION_" + disposition.upper(),
            occurred_at=now, data={"channel": "home_assistant", "disposition": disposition,
                "household_binding": binding, "source_event_id": claim.source_event_id,
                "provider_message_id": provider_message_id}, retry_count=0,
            last_error_fingerprint=None)

    def acknowledge_expression(
        self,
        claim: ProactiveExpressionClaim,
        *,
        channel: str,
        provider_message_id: str,
        now: datetime,
    ) -> None:
        if self._household_binding is not None or channel not in {"telegram", "test"}:
            raise ValueError("proactive expression channel is invalid")
        if not provider_message_id.strip() or len(provider_message_id) > 240:
            raise ValueError("proactive expression receipt is invalid")
        self._timeline.transition(
            thread_id=claim.thread_id,
            expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:expression-delivered",
            operation_id=claim.operation_id,
            phase="expression_delivered",
            status="completed",
            event_type="PROACTIVE_EXPRESSION_DELIVERED",
            occurred_at=now,
            data={
                "channel": channel,
                "provider_message_id": provider_message_id,
                "source_event_id": claim.source_event_id,
            },
            retry_count=0,
            last_error_fingerprint=None,
        )

    def acknowledge_expression_receipt(
        self,
        *,
        thread_id: str,
        revision: int,
        channel: str,
        provider_message_id: str,
        now: datetime,
    ) -> None:
        state = self._timeline.load(thread_id)
        if (
            state.phase != "expression_claimed"
            or state.status != "active"
            or state.revision != revision
        ):
            raise CheckpointConflict("proactive expression claim is stale")
        prepared = self._prepared_expression(thread_id)
        claim = ProactiveExpressionClaim(
            thread_id,
            state.operation_id or str(prepared["source_event_id"]),
            state.revision,
            state.retry_count,
            str(prepared["source_event_id"]),
            str(prepared["expression"]),
            int(prepared["urgency"]),
        )
        self.acknowledge_expression(
            claim,
            channel=channel,
            provider_message_id=provider_message_id,
            now=now,
        )

    def fail_expression(
        self, claim: ProactiveExpressionClaim, error: Exception, *, now: datetime
    ) -> None:
        # A transport exception may include the bot URL, recipient or message.
        error_text = "proactive expression acceptance is ambiguous"
        self._timeline.transition(
            thread_id=claim.thread_id,
            expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:expression-ambiguous",
            operation_id=claim.operation_id,
            phase="expression_ambiguous",
            status="needs_help",
            event_type="PROACTIVE_EXPRESSION_AMBIGUOUS",
            occurred_at=now,
            data={"reason": error_text, "source_event_id": claim.source_event_id},
            retry_count=3,
            last_error_fingerprint=hashlib.sha256(error_text.encode()).hexdigest(),
        )

    def fail_before_dispatch(
        self, claim: SensoryDecisionClaim, error: Exception, *, now: datetime,
    ) -> None:
        """The live caller never entered the adapter; bound retries to this source.

        This is not a recovery rule for old dispatch markers or lost processes.
        A changed revision/uncertain outcome cannot be reclassified as unspent.
        """
        state = self._timeline.load(claim.thread_id)
        if (isinstance(error, AutonomousUsageUncertain)
                or not claim.thread_id.startswith(self._decision_prefix)
                or state.phase not in {"will_claimed", "will_model_started"}
                or state.status != "active" or state.revision != claim.revision
                or state.operation_id != claim.operation_id
                or self._event_from_thread(claim.thread_id, latest=True) != claim.event):
            raise CheckpointConflict("preparation failure claim is no longer current")
        retry_count = min(claim.retry_count + 1, 3)
        fingerprint = hashlib.sha256(f"{type(error).__name__}: {error}".encode()).hexdigest()
        self._timeline.transition(
            thread_id=claim.thread_id, expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:preparation-failed:{claim.revision + 1}",
            operation_id=claim.operation_id, phase="will_preparation_failed",
            status="needs_help" if retry_count >= 3 else "failed",
            event_type="WILL_PREPARATION_FAILED", occurred_at=now,
            data={"reason": "decision_preparation_failed", "source_event_id": claim.event.source_event_id,
                  "provider_dispatched": False, "model_dispatch_started": False,
                  "failure_type": type(error).__name__, "failure_fingerprint": fingerprint,
                  "usage": None, "retry_count": retry_count},
            retry_count=retry_count, last_error_fingerprint=fingerprint,
        )

    def fail(
        self,
        claim: SensoryDecisionClaim,
        error: Exception,
        *,
        now: datetime,
        _local_model_returned: bool = False,
    ) -> None:
        state = self._timeline.load(claim.thread_id)
        from eva.application.conversation import ConversationModelUsage
        usage = getattr(error, "model_usage", None)
        measured_invalid_decision = (
            not isinstance(error, AutonomousUsageUncertain)
            and getattr(error, "validation_failure_stage", None) == "sensory_decision"
            and isinstance(usage, ConversationModelUsage)
            and usage.measurement == "measured"
            and all(type(value) is int and value >= 0 for value in (
                usage.model_attempts, usage.tool_calls, usage.input_tokens, usage.output_tokens))
            and usage.model_attempts >= 1)
        if measured_invalid_decision:
            # The host adapter received a measured terminal response but rejected
            # its decision. It grants no expression, initiative, effect or replay.
            if (state.phase != "will_model_started" or state.status != "active"
                    or state.revision != claim.revision or state.operation_id != claim.operation_id
                    or not claim.thread_id.startswith(self._decision_prefix)
                    or self._event_from_thread(claim.thread_id, latest=True) != claim.event):
                raise CheckpointConflict("rejected sensory response claim is no longer current")
            import re
            code = getattr(error, "validation_failure_code", "invalid_decision")
            if not isinstance(code, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) is None:
                code = "invalid_decision"
            fingerprint = hashlib.sha256(f"{type(error).__name__}: {error}".encode()).hexdigest()
            self._timeline.transition(
                thread_id=claim.thread_id, expected_revision=claim.revision,
                checkpoint_id=f"{claim.thread_id}:decision-rejected:{claim.revision + 1}",
                operation_id=claim.operation_id, phase="will_decision_rejected", status="completed",
                event_type="WILL_DECISION_REJECTED", occurred_at=now,
                data={"reason": "measured_sensory_response_rejected",
                    "source_event_id": claim.event.source_event_id, "usage": usage.to_wire(),
                    "validation_failure_stage": "sensory_decision", "validation_failure_code": code,
                    "failure_type": type(error).__name__, "failure_fingerprint": fingerprint,
                    "decision_valid": False, "effects_applied": False, "automatic_retry": False},
                retry_count=claim.retry_count, last_error_fingerprint=fingerprint)
            return
        if isinstance(error, AutonomousUsageUncertain) or state.phase == "will_model_started":
            local_proof = {}
            if (_local_model_returned is True and self._household_binding is not None
                    and state.phase == "will_model_started" and state.status == "active"
                    and state.revision == claim.revision and state.operation_id == claim.operation_id
                    and self._matches_household_event(claim.event)
                    and claim.event.event_type == "household_observation_review"
                    and self._event_from_thread(claim.thread_id, latest=True) == claim.event):
                started = self._timeline.events(claim.thread_id)[-1]
                if (started.event_type == "WILL_MODEL_STARTED"
                        and started.payload["data"].get("household_recovery_contract")
                            == "HouseholdProspectiveRecovery/v1"):
                    local_proof = {"local_model_end": {"contract": "SensoryLocalModelReturn/v1",
                        "source_event_id": claim.event.source_event_id, "operation_id": claim.operation_id,
                        "claim_revision": claim.revision, "error_fingerprint": hashlib.sha256(
                            f"{type(error).__name__}: {error}".encode()).hexdigest()}}
            failure_metadata = {}
            http_status = getattr(error, "failure_http_status_code", None)
            if type(http_status) is int and 100 <= http_status <= 599:
                failure_metadata["failure_http_status_code"] = http_status
            # A new request cannot recover the missing measurement of this one.
            # Keep the uncertainty durable instead of spending another attempt.
            self._timeline.transition(
                thread_id=claim.thread_id,
                expected_revision=claim.revision,
                checkpoint_id=f"{claim.thread_id}:usage-uncertain:{claim.revision + 1}",
                operation_id=claim.operation_id,
                phase="will_usage_uncertain", status="needs_help",
                event_type="WILL_USAGE_UNCERTAIN", occurred_at=now,
                data={"reason": "autonomous_provider_usage_unverified", "usage": None,
                      "source_event_id": claim.event.source_event_id,
                      # A dispatch marker precedes context preparation. It does
                      # not prove that the provider was called or that missing
                      # usage caused the failure. Retain the actual exception
                      # without persisting potentially private exception text.
                      "failure_type": type(error).__name__,
                      "failure_fingerprint": hashlib.sha256(
                          f"{type(error).__name__}: {error}".encode()
                      ).hexdigest(),
                      "provider_usage_error": isinstance(error, AutonomousUsageUncertain),
                      **local_proof, **failure_metadata},
                retry_count=claim.retry_count + 1,
                last_error_fingerprint=hashlib.sha256(b"autonomous_provider_usage_unverified").hexdigest(),
            )
            return
        self._timeline.record_recovery_failure(
            thread_id=claim.thread_id,
            expected_revision=claim.revision,
            checkpoint_id=f"{claim.thread_id}:will-failed:{claim.retry_count + 1}",
            operation_id=claim.operation_id,
            error_text=f"{type(error).__name__}: {error}",
            occurred_at=now,
        )

    def _event_from_thread(self, thread_id: str, *, latest: bool = False) -> SensoryEvent:
        return self._observed_event(self._timeline.events(thread_id), latest=latest)

    @staticmethod
    def _observed_event(
        events: tuple[TimelineEvent, ...], *, latest: bool = False,
    ) -> SensoryEvent:
        if not events or events[0].event_type != "SENSORY_EVENT_OBSERVED":
            raise RuntimeError("sensory event admission is missing")
        observation = events[0]
        if latest:
            observation = next(
                (event for event in reversed(events) if event.event_type == "SENSORY_EVENT_REVALIDATED"),
                observation,
            )
        data = observation.payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("sensory event admission is malformed")
        payload = data.get("payload")
        source = data.get("source")
        source_event_id = data.get("source_event_id")
        event_type = data.get("event_type")
        if (
            not isinstance(payload, dict)
            or not isinstance(source, str)
            or not isinstance(source_event_id, str)
            or not isinstance(event_type, str)
        ):
            raise RuntimeError("sensory event fields are malformed")
        return SensoryEvent(
            source,
            source_event_id,
            event_type,
            observation.occurred_at,
            payload,
        )

    def _prepared_expression(self, thread_id: str) -> dict[str, object]:
        data = self._prepared_expression_data(self._timeline.events(thread_id))
        return {
            key: data[key] for key in (
                "expression", "source_event_id", "urgency",
                "expression_expires_at_epoch", "expression_guard_sha256", "private_contact",
            ) if key in data
        }

    @staticmethod
    def _prepared_expression_data(events: tuple[TimelineEvent, ...]) -> dict[str, JsonValue]:
        for event in reversed(events):
            if event.event_type != "PROACTIVE_EXPRESSION_PREPARED":
                continue
            data = event.payload.get("data")
            if not isinstance(data, dict):
                break
            expression = data.get("expression")
            source_event_id = data.get("source_event_id")
            urgency = data.get("urgency")
            if (
                isinstance(expression, str)
                and expression.strip()
                and isinstance(source_event_id, str)
                and type(urgency) is int
            ):
                return data
            break
        raise RuntimeError("proactive expression preparation is missing")

    def _cooldown_applies(
        self,
        claim: SensoryDecisionClaim,
        decision: FreeWillDecision,
        *,
        now: datetime,
    ) -> bool:
        states = self._timeline.list_checkpoints(
            thread_prefix=self._decision_prefix,
            phases=("expression_pending", "expression_claimed", "expression_delivered", "expression_offered"),
            statuses=("completed", "active", "failed"),
            updated_before=now,
            limit=64,
        )
        entity_ids = _observation_entity_ids(claim.event)
        for state in states:
            age = now - state.updated_at
            if age > timedelta(minutes=30):
                continue
            try:
                events = self._timeline.events(state.thread_id)
                prepared_data = self._prepared_expression_data(events)
            except RuntimeError:
                continue
            prior_entity = prepared_data.get("entity_id")
            prior_entities = {prior_entity} if isinstance(prior_entity, str) else set()
            retained_entities = prepared_data.get("entity_ids")
            if isinstance(retained_entities, list):
                prior_entities.update(value for value in retained_entities if isinstance(value, str))
            if not prior_entities:
                prior_entities = _observation_entity_ids(self._observed_event(events))
            if entity_ids & prior_entities:
                return True
            if decision.urgency < 3 and age <= timedelta(minutes=5):
                return True
        return False


def _observation_entity_id(event: SensoryEvent) -> str | None:
    """Read the normalized source entity for ordinary and bound shared events."""
    payload = event.payload
    if event.source == "household-initiative" and event.event_type == "household_observation_review":
        observation = payload.get("observation")
        payload = observation.get("payload", {}) if isinstance(observation, dict) else {}
    value = payload.get("entity_id") if isinstance(payload, dict) else None
    return value if isinstance(value, str) and value else None


def _observation_entity_ids(event: SensoryEvent) -> set[str]:
    value = _observation_entity_id(event)
    if value is not None:
        return {value}
    observation = event.payload.get("observation")
    payload = observation.get("payload", {}) if isinstance(observation, dict) else {}
    members = payload.get("observations", ()) if isinstance(payload, dict) else ()
    return {item["payload"]["entity_id"] for item in members
            if isinstance(item, dict) and isinstance(item.get("payload"), dict)
            and isinstance(item["payload"].get("entity_id"), str)}


__all__ = ["PostgresSensoryEventStore"]

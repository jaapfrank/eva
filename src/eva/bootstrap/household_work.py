"""Explicit server composition for household public work; no default activation.

The authenticated connector selects the device and core-issued session before
model arguments reach this facade. The sponsor never becomes the voice actor.
"""

from datetime import timedelta
from eva.application.work_failure_notice import delivery_outcome
from eva.adapters.postgres.work_failure_notice import failure_notice_cutoff, deliverable_states

import hmac
from uuid import NAMESPACE_URL, UUID, uuid5
import sqlalchemy as sa
from eva.adapters.postgres.delegated_work import (
    PostgresDelegatedWorkStore,
    DelegatedWorkNotFound,
)
from eva.adapters.postgres.household_work_sessions import HouseholdWorkSessions
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.adapters.postgres.operational_timeline import (
    external_timeline_scope,
    operational_events,
    insert_initial_timeline_thread,
    transition_timeline_thread,
    operational_checkpoints,
)
from eva.application.task_runtime import engine as native_engine
from eva.application.conversation import ConversationTurn
from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_work import HouseholdWorkOrigin, PublicResearchRequest
from eva.contracts.timestamps import parse_utc_timestamp


def pending_household_results(connection, store, now):
    """Select retained, unsent outcomes without tying them to a foreground lease."""
    from eva.adapters.postgres.current_catalog import delegated_work_runs as runs
    claimed = sa.exists(sa.select(1).select_from(
        operational_events.outerjoin(operational_checkpoints,
            (operational_events.c.tenant_id == operational_checkpoints.c.tenant_id)
            & (operational_events.c.installation_id == operational_checkpoints.c.installation_id)
            & (operational_events.c.thread_id == operational_checkpoints.c.thread_id))).where(
        sa.or_(operational_checkpoints.c.phase.is_(None), operational_checkpoints.c.phase != "deferred"),
        operational_events.c.tenant_id == runs.c.tenant_id,
        operational_events.c.installation_id == runs.c.installation_id,
        operational_events.c.event_type == "HOUSEHOLD_WORK_RESULT_CLAIMED",
        operational_events.c.payload["data"]["work_id"].astext == runs.c.work_id))
    cutoff = failure_notice_cutoff(connection, store, now)
    return sa.select(runs.c.work_id, runs.c.spec_payload, runs.c.completed_at).where(
        runs.c.tenant_id == store.scope.tenant_id,
        runs.c.installation_id == store.scope.installation_id,
        runs.c.spec_payload["audience"].astext == "household",
        deliverable_states(runs, cutoff), runs.c.stop_requested_at.is_(None),
        runs.c.retention_until > now, ~claimed)


class HouseholdWorkServer:
    def __init__(self, engine, scope, authority):
        from eva.bootstrap.delegated_research import HouseholdResearchProfile

        if not isinstance(authority.profile, HouseholdResearchProfile):
            raise ValueError("household work requires its distinct worker release")
        authority.validate_current()
        self.conversation_scope = external_timeline_scope(
            authority.policy.tenant_id, authority.policy.installation_id,
            "household conversation scope required",
        )
        self.authority = authority
        self.store = PostgresDelegatedWorkStore(
            engine,
            scope,
            household_authorizer=authority.validate_spec,
            household_clock=authority.clock,
        )
        # Readiness must prove the sponsor exists in this storage scope; valid
        # voice consent alone cannot authorize durable work in another scope.
        self.store.validate_admission_authority(
            owner_principal_id=authority.policy.owner_principal_id,
            principal_binding_id=authority.policy.principal_binding_id,
        )
        self.sessions = HouseholdWorkSessions(self.store, authority)

    def authenticate(self, token, satellite_id, device_id):
        self.authority.validate_device(satellite_id, device_id)
        if not isinstance(token, str) or not hmac.compare_digest(
            token, self.authority.voice.token
        ):
            raise ValueError("household connector authentication failed")

    def open_session(self, *, token, satellite_id, device_id):
        self.authenticate(token, satellite_id, device_id)
        return self.sessions.open(satellite_id, device_id)

    def session(self, *, token, satellite_id, device_id, session_id):
        self.authenticate(token, satellite_id, device_id)
        binding = self.sessions.read(session_id, satellite_id, device_id)
        return HouseholdWorkService(self, binding, token)


    def explicit_delivery_session(self, work_id):
        from eva.adapters.postgres.household_work_destination import read_destination
        with self.store._engine.begin() as connection:
            self.store._scope(connection)
            data = read_destination(connection, self.store.scope, work_id)
            if data is None:
                raise ValueError("explicit household destination absent")
            from eva.contracts.delegated_work import HouseholdWorkOrigin
            # The destination record is only a locator; the store revalidates
            # the sealed task and its authorized destination before any output.
            from eva.adapters.postgres.current_catalog import delegated_work_runs as runs
            origin = connection.scalar(sa.select(runs.c.spec_payload).where(
                runs.c.tenant_id == self.store.scope.tenant_id,
                runs.c.installation_id == self.store.scope.installation_id,
                runs.c.work_id == work_id))
            if origin is None:
                raise ValueError("explicit household task absent")
            origin = HouseholdWorkOrigin.model_validate(origin["origin"])
        binding = self.sessions.read_retained_household(origin.session_id, origin.satellite_id, origin.device_id)
        return HouseholdWorkService(self, binding, self.authority.voice.token,
            delivery_only=True, explicit_work_id=work_id)

    def delivery_session(self, *, token, satellite_id, device_id, session_id):
        """Bind stored native output without reopening the foreground session."""
        self.authenticate(token, satellite_id, device_id)
        binding = self.sessions.read_retained_native(session_id, satellite_id, device_id)
        return HouseholdWorkService(self, binding, token, delivery_only=True)


class HouseholdWorkService:
    def __init__(self, server, binding, token, *, delivery_only=False, explicit_work_id=None):
        self._delivery_only = delivery_only
        self._explicit_work_id = explicit_work_id
        self.server, self.store, self.binding, self._token = (
            server,
            server.store,
            binding,
            token,
        )
        self.research_profile = server.authority.profile
        self.digital_profile = getattr(server.authority, "digital_profile", None)

    @property
    def _owner(self):
        policy = self.server.authority.policy
        return dict(
            owner_principal_id=policy.owner_principal_id,
            principal_binding_id=policy.principal_binding_id,
        )

    def current(self, operation="read"):
        b = self.binding
        self.server.authenticate(self._token, b["satellite_id"], b["device_id"])
        if self._delivery_only:
            if operation != "read":
                raise ValueError("stored household output cannot control a foreground session")
            reader = (self.server.sessions.read_retained_household if self._explicit_work_id
                else self.server.sessions.read_retained_native)
            actual = reader(b["session_id"], b["satellite_id"], b["device_id"])
        else:
            actual = self.server.sessions.read(
                b["session_id"], b["satellite_id"], b["device_id"], operation=operation)
        if actual != b:
            raise ValueError("household session binding changed")
        self.store.validate_admission_authority(**self._owner)

    def _make_turn(self, request_id, text):
        self.current()
        if str(UUID(request_id)) != request_id:
            raise ValueError("household request identifier invalid")
        b = self.binding
        ref = HouseholdConsentReference(
            b["actor_id"], b["household_id"], b["consent_operation_id"]
        )
        turn = ConversationTurn(
            b["tenant_id"],
            b["installation_id"],
            b["actor_id"],
            b["conversation_id"],
            b["conversation_id"] + ":request:" + request_id,
            text,
            self.server.authority.clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
            MemoryAudience.household(
                principal_id=b["actor_id"],
                household_id=b["household_id"],
                consent_ref=ref,
            ),
        )
        return turn

    def turn(self, request_id, text):
        if self._delivery_only:
            raise ValueError("stored household output cannot admit user input")
        turn = self._make_turn(request_id, text)
        return PostgresConversationJournal(
            self.store._engine, self.server.conversation_scope
        ).admit_household_ingress(turn, validate_current=self.validate_authority)

    def control_turn(self):
        """Bound transport context, not a user message or a new ingress event."""
        return self._make_turn(str(uuid5(NAMESPACE_URL,
            "household-work-control:" + self.binding["session_id"])), "Werkresultaat")

    def available_for(self, turn):
        return native_engine().household_work_allowed(turn, self.binding)

    def validate_authority(self, turn):
        self.current()
        if not self.available_for(turn):
            raise ValueError("household turn differs from its originating session")

    def origin(self, turn):
        p = self.server.authority.policy
        return HouseholdWorkOrigin.model_validate(dict(
            contract="HouseholdWorkOrigin/v1",
            schema_version=1,
            **self.binding,
            household_policy_id=p.household_policy_id,
            research_policy_id=p.policy_id,
            message_id=turn.message_id,
            received_at=turn.occurred_at,
        ))

    def _request_access(self, work, turn):
        origin = self.origin(turn)
        return ({} if work.spec.origin.destination() == origin.destination() else
                {"household_request_origin": origin})

    def _load(self, work_id, origin, *, include_native=True, read_only=False):
        self.current()
        if self._delivery_only:
            if self._explicit_work_id is not None and work_id != self._explicit_work_id:
                raise ValueError("explicit destination belongs to another task")
            return self.store.load(work_id, **self._owner, household_origin=origin,
                household_delivery_binding=self.binding,
                household_explicit_delivery=self._explicit_work_id is not None)
        try:
            work = self.store.load(work_id, **self._owner, household_origin=origin)
        except DelegatedWorkNotFound:
            if not include_native:
                raise
            rows = self._native_work(origin, work_id=work_id, limit=1, read_only=read_only)
            if not rows:
                raise
            work = rows[0]
        if self.server.authority.clock() >= work.retention_until:
            raise DelegatedWorkNotFound("household result expired")
        return work

    def _native_work(self, current_origin, *, work_id=None, parent_ids=None, limit=21, read_only=False):
        """Read shared household work through the current admitted device turn."""
        from eva.adapters.postgres.current_catalog import delegated_work_runs as runs
        self.current()
        bindings = {item["session_id"]: item for item in
                    self.server.sessions.continuity_bindings(self.binding,
                        work_id=work_id, parent_ids=parent_ids, limit=limit, read_only=read_only)}
        now = self.server.authority.clock()
        with self.store._engine.begin() as connection:
            self.store._scope(connection)
            from eva.adapters.postgres.household_work_sessions import verify_origin
            verify_origin(connection, self.store.scope, current_origin, require_open=True, now=now)
            rows = connection.execute(sa.select(runs.c.work_id, runs.c.spec_payload).where(
                runs.c.tenant_id == self.store.scope.tenant_id,
                runs.c.installation_id == self.store.scope.installation_id,
                runs.c.owner_principal_id == self._owner["owner_principal_id"],
                runs.c.principal_binding_id == self._owner["principal_binding_id"],
                runs.c.spec_payload["audience"].astext == "household",
                runs.c.spec_payload["origin"]["session_id"].astext.in_(tuple(bindings)),
                runs.c.retention_until > now,
                sa.true() if work_id is None else runs.c.work_id == work_id,
                sa.true() if parent_ids is None else runs.c.parent_task_id.in_(parent_ids),
            ).order_by(sa.case((sa.and_(runs.c.state.in_(("admitted", "call_started")),
                runs.c.stop_requested_at.is_(None)), 0), else_=1),
                runs.c.created_at.desc(), runs.c.work_id.desc()).limit(limit)).all()
        result = []
        for row in rows:
            origin = HouseholdWorkOrigin.model_validate(row.spec_payload["origin"])
            if origin.destination() != bindings.get(origin.session_id):
                raise ValueError("native work origin differs from its original session")
            result.append(self.store.load(row.work_id, **self._owner, household_origin=origin,
                **({} if origin.destination() == current_origin.destination() else
                   {("household_read_origin" if read_only else "household_request_origin"): current_origin})))
        self.current()
        return tuple(result)

    def view(self, work):
        self.current()
        from eva.adapters.postgres.household_work_destination import read_destination, validate_destination, delivery_status
        with self.store._engine.begin() as c:
            self.store._scope(c)
            selected = read_destination(c, self.store.scope, work.spec.work_id)
            status = delivery_status(c, self.store.scope, work.spec.work_id)
            destination = None
            if selected is not None:
                try:
                    validate_destination(c, self.store.scope, self.server.authority, work.spec, selected)
                    destination = {key: selected[key] for key in ("satellite_id", "transport")}
                    destination["available"] = True
                    destination["delivery_status"] = status
                except ValueError:
                    destination = {"transport": "home_assistant_announce", "available": False, "delivery_status": status}
        return native_engine().household_work_view(work, destination)

    def active_work_metadata(self, turn):
        """Project retained shared task status within the current household authority."""
        if self._delivery_only:
            raise ValueError("stored household output cannot supply foreground tools")
        self.validate_authority(turn)
        from eva.application.work_context import work_context_metadata
        now = self.server.authority.clock()
        rows = self._native_work(self.origin(turn), limit=21, read_only=True)
        return work_context_metadata(rows, now)

    def execute(
        self, operation, turn, *, request_key, research=None, work_id=None, task=None, prior_work_id=None, revision=None, destination=None, destination_satellite_id=None
    ):
        if self._delivery_only:
            raise ValueError("stored household output cannot execute user work")
        self.validate_authority(turn)
        native = native_engine()
        native.household_work_operation(operation, task, request_key)
        turn = PostgresConversationJournal(
            self.store._engine, self.server.conversation_scope
        ).admit_household_ingress(turn, validate_current=self.validate_authority)
        origin = self.origin(turn)
        native.household_work_arguments(operation, dict(research=research, work_id=work_id, prior_work_id=prior_work_id,
            revision=revision, destination=destination, destination_satellite_id=destination_satellite_id),
            self.server.authority)
        if operation == "household_destination":
            work = self._load(destination["work_id"], origin, read_only=True)
            if work.stop_requested_at is not None:
                raise ValueError("stopped work cannot be routed")
            from eva.adapters.postgres.household_work_destination import save_destination
            with self.store._engine.begin() as connection:
                self.store._scope(connection)
                self.validate_authority(turn)
                data = save_destination(connection, self.store.scope, self.server.authority,
                    work.spec, origin, destination["satellite_id"], request_key)
            return {"status": "destination_saved", "work": self.view(work),
                "destination": {key: data[key] for key in ("satellite_id", "transport")},
                "voice": "configured_home_assistant_announcement_voice", "delivered": False}
        if operation == "revise_digital":
            from eva.bootstrap.household_work_corrections import revise_household_work
            return revise_household_work(self, turn, request_key, revision)
        if operation == "digital":
            from eva.bootstrap.household_digital_work import admit_household_digital
            return admit_household_digital(self, turn, request_key, task, destination_satellite_id=destination_satellite_id)
        if operation == "stop_related":
            from eva.application.related_work import stop_related_work
            from eva.bootstrap.household_work_corrections import HouseholdScheduledWork
            return stop_related_work(work_id,
                inspect=lambda identifier: self.execute("related", turn,
                    work_id=identifier, request_key=request_key),
                stop=lambda identifier: self.execute("stop", turn,
                    work_id=identifier, request_key=request_key),
                cancel_schedule=(None if self.digital_profile is None else
                    HouseholdScheduledWork(self.server).cancel_chain))
        if operation == "related":
            from eva.application.related_work import related_work
            result = related_work(work_id,
                load=lambda identifier: self._load(identifier, origin),
                children=lambda parents: self._native_work(origin, parent_ids=parents, limit=65),
                render=lambda row: {key: value for key, value in self.view(row).items()
                                    if key not in {"result", "question", "usage"}},
                missing=DelegatedWorkNotFound)
            if self.digital_profile is not None and result.get("jobs"):
                from eva.bootstrap.household_work_corrections import HouseholdScheduledWork
                planning = HouseholdScheduledWork(self.server).related(
                    tuple(job["work_id"] for job in result["jobs"]))
                planning.pop("linked_work_ids")
                result["planning"] = planning
                result["truncated"] = result["truncated"] or planning["truncated"]
            return result
        if operation == "list":
            return native.household_work_list(self, self._native_work(origin, limit=21, read_only=True))
        if prior_work_id is not None:
            prior = self._load(prior_work_id, origin)
            if (prior.state in {"admitted", "call_started"}
                    and prior.stop_requested_at is None):
                raise ValueError("research follow-up requires a finished attempt or a recorded stop")
        created = parse_utc_timestamp(turn.occurred_at)
        previous = None
        if operation == "research":
            public = PublicResearchRequest.model_validate(research)
            key = canonical_sha256(
                {"origin": origin.model_dump(mode="json"), "request_key": request_key}
            )
            work_id = "work:household:" + str(uuid5(NAMESPACE_URL, key))
            generation, parent = 1, prior_work_id or "household:" + key
        else:
            previous = self._load(work_id, origin, read_only=operation in {"get", "result"})
            if operation in {"get", "result"}:
                return {"work": self.view(previous)}
            if operation == "stop":
                if self.digital_profile is not None:
                    from eva.bootstrap.household_work_corrections import cancel_pending_household_resumes
                    cancel_pending_household_resumes(self.server, previous)
                return {
                    "work": self.view(
                        self.store.request_stop(
                            work_id,
                            **self._owner,
                            household_origin=previous.spec.origin,
                            **self._request_access(previous, turn),
                            now=self.server.authority.clock(),
                        )
                    )
                }
            from eva.contracts.delegated_digital_work import DelegatedHouseholdDigitalWorkSpec
            if isinstance(previous.spec, DelegatedHouseholdDigitalWorkSpec):
                from eva.bootstrap.household_digital_work import admit_household_digital
                return admit_household_digital(self, turn, request_key, None, previous=previous)
            origin = previous.spec.origin
            public = previous.spec.research
            generation, parent = previous.spec.generation + 1, previous.spec.work_id
            work_id = "work:eva-resume:" + str(
                uuid5(self.store.scope.installation_id, f"{parent}:{generation}")
            )
        expiry = parse_utc_timestamp(self.server.authority.policy.expires_at)
        spec = self.research_profile.build_spec(
            research=public.to_payload(),
            origin=origin.to_payload(),
            destination_sha256=canonical_sha256(
                dict(
                    origin=origin.destination(), work_id=work_id, generation=generation
                )
            ),
            work_id=work_id,
            generation=generation,
            parent_task_id=parent,
            episode_id=str(
                uuid5(
                    NAMESPACE_URL,
                    "household-public-research:"
                    + canonical_sha256(origin.destination()),
                )
            ),
            owner_principal_id=str(self._owner["owner_principal_id"]),
            principal_binding_id=str(self._owner["principal_binding_id"]),
            task=public.question,
            created_at=created,
            deadline=min(created + timedelta(minutes=5), expiry),
        )
        self.validate_authority(turn)
        title = previous.title if previous is not None else " ".join(public.title.split())[:120]
        try:
            saved = self.store.load(work_id, **self._owner, household_origin=origin,
                **({} if previous is None else self._request_access(previous, turn)))
        except DelegatedWorkNotFound:
            pass
        else:
            # Replaying an older admission must keep its immutable stored title.
            title = saved.title
        from eva.adapters.postgres.household_work_destination import admit_with_destination
        admitted = admit_with_destination(self, turn, request_key=request_key,
            destination_satellite_id=destination_satellite_id, spec=spec,
            title=title,
            summary="Publiek onderzoek voor de oorspronkelijke huishoudsessie.",
            worker_role="Onderzoek",
            retention_policy_id="retention:household-public-work:v1",
            retention_until=min(created + timedelta(days=7), expiry),
            occurred_at=created,
            **({} if previous is None else {"resumes_work_id": previous.spec.work_id,
                **self._request_access(previous, turn)}),
        )
        return dict(
            created=admitted.disposition == "inserted",
            work=self.view(admitted.work),
            prior_outcome_unknown=previous is not None and previous.call_id is not None,
        )

    def poll(self, turn):
        """Select unsent results in this exact session, including native busy deferrals."""
        self.validate_authority(turn)
        from eva.adapters.postgres.current_catalog import delegated_work_runs as runs

        from eva.adapters.postgres.household_work_destination import destination_exists
        with self.store._engine.begin() as c:
            self.store._scope(c)
            candidate = c.scalar(pending_household_results(c, self.store,
                self.server.authority.clock()).with_only_columns(runs.c.work_id).where(
                runs.c.spec_payload["origin"]["session_id"].astext == self.binding["session_id"],
                ~destination_exists(self.store.scope, runs.c.work_id),
            ).order_by(runs.c.completed_at, runs.c.work_id).limit(1))

        return (
            None
            if candidate is None
            else self.result_delivery(turn, "claim", work_id=candidate)
        )

    def result_delivery(
        self, turn, operation, *, work_id, result_sha256=None, disposition=None
    ):
        """One durable claim; uncertain/interrupted output is never replayed."""
        self.validate_authority(turn)
        work = self._load(work_id, self.origin(turn), include_native=False)
        result = delivery_outcome(work)
        if result is None:
            return None
        binding = native_engine().household_delivery_binding(work, work_id, result)
        thread = "household-work-delivery:" + canonical_sha256(binding)
        with self.store._engine.begin() as c:
            self.store._scope(c)
            from eva.adapters.postgres.household_work_destination import output_lock, read_destination, validate_destination
            output_lock(c, work_id)
            self.validate_authority(turn)
            selected = read_destination(c, self.store.scope, work_id)
            if self._explicit_work_id is not None:
                validate_destination(c, self.store.scope, self.server.authority, work.spec, selected)
            elif selected is not None:
                if operation == "claim":
                    return None
                raise ValueError("household output has an explicit destination")
            row = (
                c.execute(
                    sa.select(operational_checkpoints)
                    .where(
                        operational_checkpoints.c.tenant_id
                        == self.store.scope.tenant_id,
                        operational_checkpoints.c.installation_id
                        == self.store.scope.installation_id,
                        operational_checkpoints.c.thread_id == thread,
                    )
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if operation == "claim" and row is not None and row["phase"] != "deferred":
                return None
            if operation == "claim" and row is None:
                insert_initial_timeline_thread(
                    c,
                    self.store.scope,
                    thread_id=thread,
                    checkpoint_id=thread + ":claimed",
                    occurred_at=self.server.authority.clock(),
                    event_type="HOUSEHOLD_WORK_RESULT_CLAIMED",
                    phase="claimed",
                    status="active",
                    data=binding,
                )
                return {**binding, "result": result.output}
            if row is None or (operation != "claim" and result_sha256 != result.output_sha256):
                raise ValueError("household result claim absent or stale")
            first = (
                c.execute(
                    sa.select(operational_events).where(
                        operational_events.c.tenant_id == self.store.scope.tenant_id,
                        operational_events.c.installation_id
                        == self.store.scope.installation_id,
                        operational_events.c.thread_id == thread,
                        operational_events.c.sequence == 1,
                    )
                )
                .mappings()
                .one()
            )
            if first["payload"]["data"] != binding or bytes(
                first["payload_sha256"]
            ).hex() != canonical_sha256(first["payload"]):
                raise ValueError("household result claim corrupt")
            step = native_engine().household_delivery_step(row, thread, operation, disposition)
            if step is not None:
                transition_timeline_thread(c, self.store.scope, **step,
                    occurred_at=self.server.authority.clock(), data=binding)
            return {**binding, "result": result.output} if operation == "claim" else binding


class HouseholdWorkActions(PostgresDelegatedWorkActions):
    _service: HouseholdWorkService

    @property
    def action_names(self):
        return native_engine().household_action_names(self._service.digital_profile is not None)

    def conversation_tools(self: "HouseholdWorkActions | None" = None, *, include_digital: bool = False, **kwargs):
        if self is not None:
            include_digital = self._service.digital_profile is not None
        from eva.application.conversation import ConversationToolDescriptor
        tools = PostgresDelegatedWorkActions.conversation_tools(include_research=True, include_digital=True)
        destination = ConversationToolDescriptor("set_household_work_destination",
            "Bewaar op expliciet verzoek de afleverplek van één nog niet aangeboden openbare huishoudtaak. Gebruik een work_id en een toegelaten assist_satellite uit HA-inventaris; raad geen kamer-ID. Dit gebruikt HA announce met diens ingestelde stem, niet gegarandeerd de Codexstem. Geen privéresultaten. Na een eerdere afleverclaim is wijzigen niet toegestaan.",
            {"type": "object", "additionalProperties": False, "required": ["destination"], "properties": {
                "destination": {"type": "object", "additionalProperties": False,
                    "required": ["work_id", "satellite_id"], "properties": {
                        "work_id": {"type": "string", "minLength": 1, "maxLength": 240},
                        "satellite_id": {"type": "string", "minLength": 1, "maxLength": 200}}}}},
            "Destination_saved bevestigt alleen de opgeslagen HA-aankondigingsplek, niet aflevering of horen.")
        return native_engine().household_tools(tools, include_digital, destination)

    def operation_spec(self, name):
        return ("household_destination", "destination") if name == "set_household_work_destination" else super().operation_spec(name)

    def optional_arguments(self, operation):
        return {"destination_satellite_id"} if operation in {"research", "digital"} else set()

    def _validate_saved(self, turn, receipt):
        if receipt is not None:
            self._service.validate_authority(turn)
            identifiers, read_only, requested = native_engine().household_saved(receipt)
            for work_id in identifiers:
                loaded = self._service._load(work_id, self._service.origin(turn), read_only=read_only)
                if requested:
                    from eva.adapters.postgres.household_work_destination import read_destination, validate_destination
                    store = self._service.store
                    with store._engine.begin() as c:
                        store._scope(c)
                        selected = validate_destination(c, store.scope, self._service.server.authority,
                            loaded.spec, read_destination(c, store.scope, loaded.spec.work_id))
                        if selected["satellite_id"] != requested:
                            raise ValueError("household destination receipt has been superseded")
        return receipt

    def pending(self, turn, *, step_index=0):
        return self._validate_saved(turn, super().pending(turn, step_index=step_index))

    def execute(self, turn, call, *, step_index=0):
        return self._validate_saved(
            turn, super().execute(turn, call, step_index=step_index)
        )

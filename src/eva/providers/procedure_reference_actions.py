"""Opt-in ordinary conversation tools for explicitly reusable, verified documents."""
from dataclasses import asdict, replace
from datetime import datetime, UTC
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationConflict, ConversationToolDescriptor
from eva.application.procedure_references import ProcedureReferences, ResolvedProcedure, ProcedureScope, ProcedureReferenceRejected, _instant, procedure_action_thread_id
from eva.adapters.postgres.memory_outbox import PostgresMemoryOutbox
from eva.adapters.postgres.procedure_reference_host import PostgresProcedureReferenceHost
from eva.application.task_runtime import engine as native_engine
from eva.application.background_execution import background_execution_namespace, authorize_background_dispatch
from eva.providers.contracts import ProviderContribution
from eva.providers.mcp_autonomy import _SourceTurnLoader
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, CheckpointConflict
from eva.contracts.canonical_json import canonical_sha256

_RUN = "run_reusable_procedure"

_NAMES = ("designate_reusable_procedure", "list_reusable_procedures", "resolve_reusable_procedure")

class _AuthorizedProcedureSources:
    """Recheck current authority immediately before persisting a designation."""
    def __init__(self, store, host, turn):
        self.store, self.host, self.turn = store, host, turn

    def record_source(self, document):
        self.host.require_current()
        authorize_background_dispatch(self.turn)
        return self.store.record_source(document)

    def resolve_source(self, *args, **kwargs):
        return self.store.resolve_source(*args, **kwargs)


class _ProcedureSourceLoader:
    """Owner INGRESS stays ordinary; native sources retain their separate journal."""
    def __init__(self, engine, authority, native_authority_loader=None):
        self.engine = engine
        self.authority = authority
        self.native_authority_loader = native_authority_loader

    def native_authority(self):
        from eva.application.initiative_execution import current_initiative
        guard = current_initiative()
        if guard is not None:
            return guard.authority
        if self.native_authority_loader is None:
            raise ConversationConflict("native procedure source authority is unavailable")
        return self.native_authority_loader()

    def __call__(self, source):
        if not isinstance(source, dict) or not isinstance(source.get("conversation_id"), str):
            raise ConversationConflict("procedure source identity is invalid")
        if not source["conversation_id"].startswith("initiative-task:"):
            return _SourceTurnLoader(self.engine, self.authority)(source)
        from eva.application.initiative_execution import current_initiative
        guard = current_initiative()
        if guard is not None:
            turn = guard.turn
            expected = {key: getattr(turn, key) for key in
                        ("tenant_id", "installation_id", "principal_id", "conversation_id", "message_id")}
            expected["audience"] = {"kind": "private_person", "principal_id": turn.principal_id}
            if source == expected:
                guard.check(turn)
                self.authority.authorize_turn(turn)
                return turn
        turn = self.native_authority().retained_procedure_source(source=source, now=datetime.now(UTC))
        self.authority.authorize_turn(turn)
        return turn

    def native_source_active(self, scope, message):
        from eva.application.initiative_execution import current_initiative
        guard = current_initiative()
        if guard is not None:
            turn = guard.turn
            if (message == turn.message_id and all(getattr(scope, key) == getattr(turn, key)
                    for key in ("tenant_id", "installation_id", "principal_id", "project_id"))):
                guard.check(turn)
                self.authority.authorize_turn(turn)
                return True
        turn = self.native_authority().retained_procedure_source(scope=scope, message=message,
                                                                now=datetime.now(UTC))
        self.authority.authorize_turn(turn)
        return True


class ProcedureReferenceActions:
    action_names = _NAMES
    supports_indexed_steps = True
    parallel_context_reads = True

    def __init__(self, engine, *, authority, gateway_factory, clock=None, authorize_turn=None, private_owner_resolver=None, executor=None, native_authority_loader=None):
        self.source_loader = _ProcedureSourceLoader(engine, authority, native_authority_loader)
        self.executor = executor
        self.action_names = _NAMES if executor is None else (*_NAMES, _RUN)
        self.engine, self.authority, self.gateway_factory = engine, authority, gateway_factory
        self.authorize_turn = authorize_turn
        self.private_owner_resolver = private_owner_resolver
        self.clock = clock or (lambda: datetime.now(UTC).replace(microsecond=0).isoformat())

    def _host(self, turn):
        if self.authorize_turn is not None:
            self.authorize_turn(turn)
        host = PostgresProcedureReferenceHost(self.engine, turn=turn, authority=self.authority,
                                              gateway_factory=self.gateway_factory,
                                              load_source_turn=self.source_loader,
                                              private_owner_resolver=self.private_owner_resolver)
        host.require_current()
        return host

    def _scopes(self, turn):
        """Keep persisted source identities intact; expand only a fresh owner bridge."""
        self._host(turn)
        principals = (turn.principal_id,)
        if self.private_owner_resolver is not None:
            aliases = self.private_owner_resolver.aliases(turn)
            principals += tuple(p for p in aliases if p != turn.principal_id)
        return tuple(ProcedureScope(turn.tenant_id, turn.installation_id, p, turn.project_id)
                     for p in principals)

    def resolve_improvement_source(self, turn, document_id, *, resource_path=None):
        """Host-only fresh source binding for the existing component evaluator."""
        host = self._host(turn)
        from eva.application.initiative_execution import current_initiative
        guard = current_initiative()
        if guard is not None and hasattr(guard, "authorize_reference"):
            guard.authorize_reference(document_id)
        store = PostgresMemoryOutbox(self.engine, tenant_id=turn.tenant_id,
                                    installation_id=turn.installation_id)
        service = ProcedureReferences(store, host)
        for scope in self._scopes(turn):
            refs = service.resolve_candidates(scope, (document_id,), now=self.clock())
            if not refs:
                continue
            result = native_engine().procedure_target(refs, scope, resource_path)
            host.require_scope(scope)
            host.require_current()
            return result
        raise ProcedureReferenceRejected("saved improvement source unavailable")

    def resolve_contribution_artifact(self, turn, source_work_id, artifact_path):
        """Read an actual saved result from the same current private owner."""
        import hashlib
        import sqlalchemy as sa
        from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
        from eva.adapters.postgres.operational_timeline import operational_events
        from eva.application.background_execution import BackgroundExecutionScope, background_execution_namespace
        from eva.application.procedure_references import verified_saved_artifact
        from eva.contracts.delegated_digital_work import (
            DelegatedDigitalWorkSpec, DelegatedInitiativeDigitalWorkSpec,
        )
        host = self._host(turn)
        resolver = self.private_owner_resolver
        if resolver is None or resolver(turn) is None:
            raise ProcedureReferenceRejected("private contribution owner unavailable")
        store = PostgresDelegatedWorkStore(self.engine, resolver._scope)
        work = store.load(source_work_id, owner_principal_id=resolver._owner,
                          principal_binding_id=resolver._binding)
        if (not isinstance(work.spec, DelegatedDigitalWorkSpec)
                or isinstance(work.spec, DelegatedInitiativeDigitalWorkSpec)
                or work.retention_until <= datetime.now(UTC)
                or work.stop_requested_at is not None or work.state == "stopped"):
            raise ProcedureReferenceRejected("contribution source work unavailable")
        source = work.spec.source
        original = self.source_loader(source.model_dump(mode="json"))
        if resolver(original) != resolver(turn) or original.project_id != turn.project_id:
            raise ProcedureReferenceRejected("contribution belongs to another private source")
        namespace = BackgroundExecutionScope(original, work.spec.execution_id).namespace
        def check_source(candidate):
            if (candidate.spec.sha256 != work.spec.sha256
                    or candidate.retention_until <= datetime.now(UTC)
                    or candidate.stop_requested_at is not None or candidate.state == "stopped"
                    or (candidate.state not in {"failed", "succeeded", "verified"}
                        and namespace != background_execution_namespace(turn))):
                raise ProcedureReferenceRejected("contribution source is active elsewhere, stopped or changed")
        check_source(work)
        scope = ProcedureScope(original.tenant_id, original.installation_id,
                               original.principal_id, original.project_id)
        host.require_scope(scope)
        e = operational_events.c
        data = e.payload["data"]
        with self.engine.begin() as conn:
            host.timeline._scope(conn)
            ids = conn.execute(sa.select(data["action_call_id"].astext).where(
                e.tenant_id == host.authority.scope.tenant_id,
                e.installation_id == host.authority.scope.installation_id,
                e.event_type == "TOOL_REQUEST_ADMITTED", e.sequence == 1,
                data["principal_id"].astext == source.principal_id,
                data["conversation_id"].astext == source.conversation_id,
                data["source_message_id"].astext == source.message_id,
                data["execution_namespace"].astext == namespace,
                data["request_arguments"]["path"].astext == artifact_path,
                data["request_arguments"].has_key("content"),
            ).limit(2)).scalars().all()
        if len(ids) != 1:
            raise ProcedureReferenceRejected("contribution save absent or ambiguous")
        saved = host.load_save(scope, ids[0])
        args, config, message, conversation, digest, receipt_hash = verified_saved_artifact(
            scope, ids[0], saved)
        if args["path"] != artifact_path:
            raise ProcedureReferenceRejected("contribution artifact path differs")
        current = host.read_current(scope, artifact_path)
        if hashlib.sha256(current).hexdigest() != digest:
            raise ProcedureReferenceRejected("contribution artifact changed")
        host.require_scope(scope)
        fresh = store.load(source_work_id, owner_principal_id=resolver._owner,
                           principal_binding_id=resolver._binding)
        check_source(fresh)
        if self.source_loader(source.model_dump(mode="json")) != original:
            raise ProcedureReferenceRejected("contribution source changed during read")
        return {"content": current.decode("utf-8"), "content_sha256": digest,
                "source_provenance": {"source_kind": "verified_saved_digital_contribution",
                    "work_id": source_work_id, "work_spec_sha256": work.spec.sha256,
                    "source_principal_id": source.principal_id, "source_message_id": message,
                    "source_conversation_id": conversation, "execution_namespace": namespace,
                    "source_call_id": ids[0], "artifact_path": artifact_path,
                    "saved_receipt_sha256": receipt_hash, "tool_configuration_sha256": config}}

    def _candidate_page(self, store, turn, cursor):
        return native_engine().procedure_page(self._scopes(turn), cursor, store.list_sources)

    @staticmethod
    def _live(host, documents, now):
        """Check each source lazily, once, before projecting its metadata."""
        at = None
        for scope, doc in documents:
            if at is None:
                at = _instant(now)
            if _instant(doc.retention_until) > at and host.source_active(scope, doc.source_ref):
                yield scope, doc

    @staticmethod
    def _matching(store, scopes, query, now):
        return ((scope, doc) for scope in scopes
                for doc in store.matching_sources(principal_id=scope.principal_id,
                    project_id=scope.project_id, query=query, now=now))

    def available_for(self, turn):
        try:
            self._host(turn)
            return True
        except (ConversationConflict, ProcedureReferenceRejected):
            return False

    def can_continue_after(self, turn, receipt):
        """Successful native procedure receipts may continue under current authority."""
        if not native_engine().procedure_continue(receipt, self.action_names):
            return False
        self._host(turn)
        return True

    @staticmethod
    def _later_use(host, scope, reference, created_at, now):
        reader = getattr(host, "later_use", None)
        if not callable(reader) or not isinstance(created_at, str):
            return {"available": False, "observed_later_executions": None,
                    "last_used_at": None, "evidence_refs": [], "truncated": False}
        return reader(scope, reference, created_at=created_at, now=now)

    def active_context(self, turn):
        """Offer actual matching source metadata before normal model planning."""
        try:
            host = self._host(turn)
            store = PostgresMemoryOutbox(self.engine, tenant_id=turn.tenant_id, installation_id=turn.installation_id)
            now = self.clock()
            documents = self._matching(store, self._scopes(turn), turn.text, now)
            used_scopes = set()
            context = native_engine().procedure_listing(
                self._live(host, documents, now), used_scopes, None, None, None
            )
            for source_scope in used_scopes:
                host.require_scope(source_scope)
            host.require_current()
            return context
        except (ConversationConflict, ProcedureReferenceRejected):
            return ()  # no source content on a denied or invalid context

    def _slot(self, turn, step_index):
        identity = native_engine().procedure_identity(turn, step_index, background_execution_namespace(turn))
        return procedure_action_thread_id(identity)

    def pending(self, turn, *, step_index=0):
        # Every conversation probes every provider for recovery. A turn outside
        # this mandate has no procedure action here; do not block ordinary chat
        # or inspect another owner's journal. Execution remains authorized below.
        slot = self._slot(turn, step_index)
        try:
            self.authority.authorize_turn(turn)
        except ConversationConflict:
            return None
        timeline = PostgresOperationalTimeline(self.engine, self.authority.scope)
        events = timeline.events(slot)
        if not events:
            return None
        self._host(turn)
        timeline.load(events[0].thread_id)
        data = events[0].payload["data"]
        # Re-evaluate readback/authorization instead of replaying stale availability.
        return self.execute(turn, ConversationActionCall(data["call_id"], data["name"], data["arguments"]),
                            step_index=step_index)

    @staticmethod
    def conversation_tools(executor=None):
        return native_engine().procedure_tools(executor is not None, ConversationToolDescriptor)

    def contribution(self):
        return ProviderContribution("procedure_references", self.conversation_tools(self.executor), (self,))

    def execute(self, turn, call, *, step_index=0):
        from eva.application.initiative_execution import authorize_initiative_action, current_initiative
        authorize_initiative_action(turn, call.name)
        guard = current_initiative()
        if guard is not None and hasattr(guard, "authorize_procedure"):
            guard.authorize_procedure(call)
        self._host(turn)
        timeline = PostgresOperationalTimeline(self.engine, self.authority.scope)
        native = native_engine()
        identity = native.procedure_identity(turn, step_index, background_execution_namespace(turn))
        slot = procedure_action_thread_id(identity)
        events = timeline.events(slot)
        data = native.procedure_admission(identity, call, events)
        # Existing receipts keep their exact admitted bytes during replay.
        if not events:
            try:
                timeline.create_thread(thread_id=slot, checkpoint_id=slot+":admitted",
                    occurred_at=datetime.fromisoformat(turn.occurred_at.replace("Z", "+00:00")),
                    data=data, event_type="PROCEDURE_ACTION_ADMITTED", phase="procedure_action_admitted")
            except CheckpointConflict:
                pass
            events = timeline.events(slot)
        state = timeline.load(slot)
        saved = native.procedure_replay(data, events, state.phase if call.name == _RUN else None)
        if saved is not None:
            return ConversationActionReceipt(call, saved)
        if call.name == _RUN:
            timeline.transition(thread_id=slot, expected_revision=state.revision,
                checkpoint_id=slot+":execution-started", phase="procedure_execution_started", status="active",
                event_type="PROCEDURE_EXECUTION_STARTED",
                occurred_at=datetime.fromisoformat(self.clock().replace("Z", "+00:00")),
                data={"meaning": "isolated execution may start; replay is disabled"})
        result = self._execute(turn, call)
        state = timeline.load(slot)
        if state.status != "completed":
            try:
                timeline.transition(thread_id=slot, expected_revision=state.revision,
                    checkpoint_id=slot+":completed", phase="procedure_action_completed", status="completed",
                    event_type="PROCEDURE_ACTION_COMPLETED",
                    occurred_at=datetime.fromisoformat(self.clock().replace("Z", "+00:00")),
                    data={"result_sha256": canonical_sha256(result.output),
                          **({"result": result.output} if call.name == _RUN else {})})
            except CheckpointConflict:
                if timeline.load(slot).status != "completed":
                    raise
        return result

    def _execute(self, turn, call):
        native = native_engine()
        args = native.procedure_arguments(call, self.executor is not None)
        host = self._host(turn)
        store = PostgresMemoryOutbox(self.engine, tenant_id=turn.tenant_id, installation_id=turn.installation_id)
        service = ProcedureReferences(_AuthorizedProcedureSources(store, host, turn), host)
        scope = ProcedureScope(turn.tenant_id, turn.installation_id, turn.principal_id, turn.project_id)
        now = self.clock()
        if call.name == _NAMES[0]:
            source_call_id = host.current_save_call_id(scope, args["document_path"])
            source = host.load_save(scope, source_call_id)
            retention = native.procedure_designation(
                source.admission, turn, background_execution_namespace(turn), args["retention_until"], now
            )
            ref = service.designate(scope, source_call_id=source_call_id, use_when=args["use_when"],
                                    now=turn.occurred_at, retention_until=retention)
            result = {"status": "designated", "reference": asdict(ref)}
        elif call.name == _NAMES[1]:
            query = args.get("query")
            if query is None:
                scope, docs, cursor = self._candidate_page(store, turn, args.get("cursor", ""))
                scopes = (scope,)
                documents = ((scope, doc) for doc in docs)
            else:
                scopes = self._scopes(turn)
                documents = self._matching(store, scopes, query, now)
                cursor = None

            def later(scope, wire, doc):
                return self._later_use(host, scope, wire, getattr(doc, "occurred_at", None), now)

            result = native.procedure_listing(self._live(host, documents, now), None, query, cursor, later)
            for source_scope in scopes:
                host.require_scope(source_scope)
        else:
            # Only resolve and explicitly enabled execution pass the closed catalog above.
            run = call.name == _RUN
            input_data = native.procedure_input(args["input_json"]) if run else None
            refs: tuple[ResolvedProcedure, ...] = ()
            for source_scope in self._scopes(turn):
                refs = service.resolve_candidates(source_scope, (args["document_id"],), now=now)
                if refs:
                    break
            if run:
                source, input_data = native.procedure_program(refs, input_data)
                host.require_current()
                authorize_background_dispatch(turn)
                if self.executor is None:
                    raise ProcedureReferenceRejected("procedure execution is unavailable")
                report = self.executor.execute(source, input_data)
                host.require_current()
                authorize_background_dispatch(turn)
                result = native.procedure_report(next(iter(refs)).reference, report)
            else:
                result = native.procedure_resolved(refs, args)
        host.require_current()
        return ConversationActionReceipt(call, {"contract": "ProcedureReferenceAction/v1", **result})


class ProcedureReferenceProviderFactory:
    provider_id = "procedure_references"

    @staticmethod
    def load_settings():
        import os
        from eva.providers.mcp_gateway import McpGatewayProviderFactory
        enabled = os.environ.get("EVA_PROCEDURE_REFERENCES_ENABLED", "false").strip().lower()
        if enabled not in {"true", "false"}:
            raise RuntimeError("procedure reference opt-in is invalid")
        if enabled == "false":
            return None
        mandate = os.environ.get("EVA_MCP_AUTONOMY_MANDATE_FILE", "").strip()
        gateway = McpGatewayProviderFactory.load_settings()
        if not mandate or gateway is None:
            raise RuntimeError("procedure references require existing owner mandate and gateway")
        return mandate, gateway

    @staticmethod
    def native_authority(engine, settings=None):
        from uuid import UUID
        from eva.bootstrap.runtime import RuntimeSettings
        from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
        from eva.adapters.postgres.operational_timeline import TimelineScope
        from eva.bootstrap.native_initiative_work import configured_initiative_authority
        settings = settings or RuntimeSettings.from_environment()
        owner = PostgresOwnerInitiatives(engine, tenant_id=settings.background_tenant_id,
            installation_id=settings.background_installation_id,
            owner=UUID(str(settings.background_principal_id)),
            binding=UUID(str(settings.dashboard_principal_binding_id)),
            authority_scope=TimelineScope(UUID(str(settings.dashboard_tenant_id)),
                                          UUID(str(settings.dashboard_installation_id))))
        return configured_initiative_authority(owner)

    @staticmethod
    def build(settings, engine):
        from eva.providers.mcp_owner_authority import McpOwnerAuthority
        from eva.providers.mcp_gateway import McpGatewayProviderFactory
        from eva.adapters.connectors.mcp_gateway import McpGatewayToolAdapter, McpGatewayConfig
        mandate, pinned = settings
        import os
        from eva.providers.private_owner_authority import configured_private_owner_resolver
        from eva.application.memory_audience import MemoryAudience
        resolver = configured_private_owner_resolver(engine,
            tenant_id=os.environ.get("EVA_RUNTIME_TENANT_ID", ""),
            installation_id=os.environ.get("EVA_RUNTIME_INSTALLATION_ID", ""))
        authority = McpOwnerAuthority(engine, mandate, private_owner_resolver=resolver)

        def authorize_turn(turn):
            owner = authority.canonical_owner(turn)
            # This projection checks only the pinned gateway allowlist. Durable
            # ingress, save receipts and readback retain the real source identity.
            pinned.authorize_turn(replace(turn, principal_id=owner,
                audience=MemoryAudience.private_person(principal_id=owner)))

        def gateway_factory():
            current = McpGatewayProviderFactory.load_settings()
            if current != pinned:
                raise ConversationConflict("procedure gateway configuration changed")
            return McpGatewayToolAdapter(McpGatewayConfig(pinned.base_url, pinned.bearer_token,
                allow_plain_http=pinned.allow_plain_http), pinned.specs)
        from eva.adapters.connectors.procedure_execution import configured_procedure_executor
        actions = ProcedureReferenceActions(engine, authority=authority, gateway_factory=gateway_factory,
            authorize_turn=authorize_turn, private_owner_resolver=resolver,
            executor=configured_procedure_executor(),
            native_authority_loader=lambda: ProcedureReferenceProviderFactory.native_authority(engine))
        return actions.contribution()

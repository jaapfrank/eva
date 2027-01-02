"""Re-observe a single private, previously verified gateway read without a model."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING, cast

import sqlalchemy as sa

from eva.adapters.connectors.mcp_gateway import McpGatewayToolAdapter, _invocation_request_sha256
from eva.adapters.postgres.connector_results import result_capture
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.external_conversation_tools import (
    PostgresExternalConversationTools,
)
from eva.adapters.postgres.operational_timeline import (
    PostgresOperationalTimeline,
    operational_events,
)
from eva.application.background_execution import background_execution_namespace
from eva.application.guest_conversation import guest_turn
from eva.application.orchestration import AsyncToolPort
from eva.application.task_runtime import engine as task_engine


if TYPE_CHECKING:
    from eva.adapters.postgres.registered_watch import RegisteredWatch
    from eva.operations.mcp_plugins.public_watch import PublicWatchReader


def _digest(evidence, pointer, arguments=None):
    """Select an exact RFC 6901 value from a complete, verified response."""
    return task_engine().schedule_watch_digest(evidence, pointer, arguments or {})


class WorkWatchSource:
    """The schedule stores hashes and a selector. Arguments stay in the original journal."""

    def __init__(self, engine, *, authority, gateway_factory, load_source_turn, authorize_turn=None,
                 public: PublicWatchReader | None = None, registered: RegisteredWatch | None = None):
        self.engine = engine
        self.public = public
        self.registered = registered
        self.authority = authority
        self.gateway_factory = gateway_factory
        self.load_source_turn = load_source_turn
        self.authorize_turn = authorize_turn
        self.timeline = PostgresOperationalTimeline(engine, authority.scope)

    def _authorize(self, turn):
        if (turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
                or guest_turn(turn) or turn.project_id is not None or turn.observation_binding is not None
                or turn.conversation_id.startswith(("initiative-task:", "voice:", "telegram:-"))
                or background_execution_namespace(turn) is not None):
            raise ValueError("A watch requires an original private owner turn")
        if (self.authority.authorize_turn(turn) is False
                or (self.authorize_turn is not None and self.authorize_turn(turn) is False)
                or self.authority.authorize_current(phase="observe", operation_kind="read") is False):
            raise ValueError("No current read authority")
        source = {key: getattr(turn, key) for key in
                  ("tenant_id", "installation_id", "principal_id", "conversation_id", "message_id")}
        source["audience"] = {"kind": "private_person", "principal_id": turn.principal_id}
        original = self.load_source_turn(source)
        journal = PostgresConversationJournal(self.engine, self.authority.scope)
        if (original.occurred_at != turn.occurred_at or original.audience != turn.audience
                or journal._ingress_data(original) != journal._ingress_data(turn)):
            raise ValueError("Source ingress differs")
        journal.ensure_running(turn)

    def _admitted_threads(self, turn, *filters, limit=2, newest=False):
        """Match the original private turn only, excluding background executions."""
        e = operational_events.c
        data = e.payload["data"]
        scope = self.authority.scope
        statement = sa.select(e.thread_id).where(
            e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
            e.event_type == "TOOL_REQUEST_ADMITTED", e.sequence == 1,
            data["principal_id"].astext == turn.principal_id,
            data["conversation_id"].astext == turn.conversation_id,
            data["source_message_id"].astext == turn.message_id,
            ~data.has_key("execution_namespace"), *filters,
        )
        if newest:
            statement = statement.order_by(data["step_index"].as_integer().desc().nulls_last())
        with self.engine.connect() as conn:
            self.timeline._scope(conn)
            return conn.scalars(statement.limit(limit)).all()

    def _receipt(self, turn, name, origin=None) -> tuple[str, dict, dict]:
        return task_engine().schedule_watch_receipt(
            self._source_ids(turn, name, origin), name == "use_vault_service", self.timeline.load_with_events)

    def _verified(self, thread) -> tuple[str, dict, dict]:
        return task_engine().schedule_watch_receipt([thread], False, self.timeline.load_with_events)

    def _source_ids(self, turn, name, origin):
        e = operational_events.c
        data = e.payload["data"]
        filters = [data["action_name"].astext == name]
        if origin is not None:
            filters.append(e.thread_id == origin)
        if name == "use_vault_service":
            # Local discovery is not a second candidate for the observation.
            args = data["action_arguments"]
            filters.append(args["operation"].astext.in_(("connect_public", "repair_public", "request")))
            filters.append(args["service_id"].astext.startswith("public_", autoescape=True))
        return self._admitted_threads(turn, *filters, limit=9 if name == "use_vault_service" else 2, newest=True)

    def _direct(self, turn, name, admission):
        current = self.gateway_factory()
        spec = current._by_execute_name.get(admission.get("request_tool_name"))
        metadata = admission.get("receipt_output")
        step = admission.get("step_index", 0)
        if (type(step) is not int or step < 0 or not isinstance(metadata, dict)
                or spec is None or spec.descriptor.name != name
                or (spec.operation_kind != "read" and name != "use_vault_service")
                or metadata.get("transport") != "mcp_gateway"
                or metadata.get("catalog_sha256") != spec.execute_catalog_sha256
                or metadata.get("tool_configuration_sha256") != spec.configuration_sha256):
            raise ValueError("Watch source is not an active pinned read")
        # Narrow the new adapter to the one read, with a bounded transport timeout.
        config = current._config
        gateway = McpGatewayToolAdapter(replace(config, request_timeout_seconds=min(3, config.request_timeout_seconds)),
                                        (spec,))
        wrapper = PostgresExternalConversationTools(self.engine, gateway.planner(allow_unverified=True),
                                                     cast(AsyncToolPort, gateway))
        command = wrapper._request_from_admission(turn, name, admission, step, historical=True)
        return gateway, spec, command, {}

    def _bind(self, turn, name, pointer, origin=None):
        if (not isinstance(name, str) or not name or len(name) > 128
                or not isinstance(pointer, str) or len(pointer) > 256):
            raise ValueError("Invalid watch selector")
        self._authorize(turn)
        return task_engine().schedule_watch_pin(self, turn, name, pointer, self._source_ids(turn, name, origin))

    def _bound_read(self, turn, name, thread, admission, proof):
        """Resolve the currently configured adapter against its original admission."""
        if name == "use_connector_tool":
            if self.registered is None:
                raise ValueError("Registered watch unavailable")
            gateway, spec, command, registration = self.registered.resolve(turn, admission)
        else:
            gateway, spec, command, registration = self._direct(turn, name, admission)
        if command.thread_id != thread or command.tool_configuration_sha256 != spec.configuration_sha256:
            raise ValueError("Watch origin differs")
        gateway._validate_request_binding(command, spec)
        if name == "use_vault_service":
            from eva.application.skill_sources import _specs

            if (self.public is None or _specs().get(spec.configuration_sha256) != spec
                    or spec.operation_kind != "invoke" or spec.execute_tool_name != name
                    or command.arguments != admission.get("action_arguments")
                    or proof.get("source") != "mcp_gateway_invocation_response"
                    or proof.get("external_state_verified") is not False
                    or proof.get("invocation_request_sha256") != _invocation_request_sha256(command)
                    or proof.get("tool_configuration_sha256") != spec.configuration_sha256):
                raise ValueError("Expected a verified public connection")
        return gateway, command, registration

    def pin(self, turn, action_name: str, pointer: str) -> dict:
        return self._bind(turn, action_name, pointer)[0]

    def observe(self, turn, pin: dict) -> str:
        if not isinstance(pin, dict) or not pin:
            raise ValueError("Expected a pinned watch source")
        expected, gateway, command, admission, identity = self._bind(
            turn, pin.get("action_name"), pin.get("pointer"), pin.get("origin"))
        if expected != pin:
            raise ValueError("Watch pin differs from source")

        if "public" in identity:
            if self.public is None:
                raise ValueError("Public watch unavailable")
            args = expected["request"]
            self._authorize(turn)
            data = self.public.read(args["service_id"], json.loads(args["params_json"])["query"], identity["public"])
            self._authorize(turn)
            return task_engine().schedule_public_digest(data, expected["pointer"])

        def check():
            self._authorize(turn)
            if "registration" in identity:
                if self.registered is None:
                    raise ValueError("Registration unavailable")
                self.registered.recheck(turn, admission, identity["registration"])

        async def read():
            async with asyncio.timeout(7):
                await gateway.verify_catalog()
                check()
                # No effect phase and no new capture or replay of the initial response.
                with result_capture(None):
                    proof = await gateway.observe(command, None)
                check()
                if proof.disposition != "verified":
                    raise ValueError("Watch observation could not be verified")
                return _digest(proof.evidence, expected["pointer"], command.arguments)

        return asyncio.run(read())

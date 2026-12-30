"""Re-observe a single private, previously verified gateway read without a model."""

from __future__ import annotations

import asyncio
import json
import re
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
from eva.application.effect_verification import _pointer_tokens
from eva.application.guest_conversation import guest_turn
from eva.application.orchestration import AsyncToolPort
from eva.contracts.canonical_json import canonical_sha256


if TYPE_CHECKING:
    from eva.adapters.postgres.registered_watch import RegisteredWatch
    from eva.operations.mcp_plugins.public_watch import PublicWatchReader


def _digest(evidence, pointer, arguments=None):
    """Select an exact RFC 6901 value from a complete, verified response."""
    result = evidence.get("observation") if isinstance(evidence, dict) else None
    if (not isinstance(result, dict) or evidence.get("source") != "mcp_gateway_read"
            or evidence.get("observation_sha256") != canonical_sha256(result)):
        raise ValueError("Missing or invalid gateway read evidence")
    if (result.get("ok", True) is not True or result.get("success", True) is not True
            or result.get("complete", True) is not True
            or result.get("contract") == "EvaStoredConnectorResult/v1"
            or result.get("status") in ("error", "failed", "unavailable", "partial", "truncated")
            or any(result.get(key) for key in ("error", "errors", "isError", "eva_mcp_read_error",
                                               "truncated", "partial", "has_more", "nextCursor", "next_cursor"))):
        raise ValueError("Incomplete or failed watch source")
    # A one-off read may auto-select a unique account. A recurring read must never
    # silently switch accounts after vault changes, even for an unrelated pointer.
    arguments = arguments or {}
    if "service_id" in arguments or "service_id" in result:
        service = arguments.get("service_id")
        if (not isinstance(service, str) or not service.strip() or result.get("service_id") != service
                or ("source_kind" in result and result["source_kind"] != arguments.get("kind"))):
            raise ValueError("A watch requires an explicit, matching service")
    return _select(result, pointer)


def _select(result, pointer):
    for part in _pointer_tokens(pointer):
        if isinstance(result, dict) and part in result:
            result = result[part]
        elif (isinstance(result, list) and re.fullmatch(r"0|[1-9][0-9]*", part)
              and int(part) < len(result)):
            result = result[int(part)]
        else:
            raise ValueError("Invalid or missing watch selection")
    return canonical_sha256(result)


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
        ids = self._admitted_threads(turn, *filters, limit=9 if name == "use_vault_service" else 2, newest=True)
        if not ids or len(ids) > 8 or (len(ids) > 1 and name != "use_vault_service"):
            raise ValueError("Watch source is absent or ambiguous")
        candidate = self._verified(ids[0])
        if len(ids) > 1:
            # A failed attempt can precede a correction. A second successful
            # reading of the same source supersedes the first, never a different feed.
            target = self._public_target(candidate[1])
            for thread in ids[1:]:
                _, prior, proof = self._verified(thread)
                if proof.get("observation", {}).get("ok") is False:
                    continue
                if self._public_target(prior) != target:
                    raise ValueError("Ambiguous public watch")
        return candidate

    @staticmethod
    def _public_target(admission):
        args = admission["action_arguments"]
        query = json.loads(args["params_json"]).get("query", {})
        return args["service_id"], json.dumps(query, sort_keys=True, allow_nan=False)

    def _verified(self, thread) -> tuple[str, dict, dict]:
        _, events = self.timeline.load_with_events(thread)
        admission = events[0].payload["data"]
        last = events[-1].payload["data"]
        proof = last.get("proof") if isinstance(last, dict) else None
        if (events[-1].event_type != "STATE_VERIFIED" or not isinstance(proof, dict)
                or not isinstance(admission, dict) or "execution_namespace" in admission
                or not isinstance(proof.get("evidence"), dict)):
            raise ValueError("Watch source has no verified receipt")
        return thread, admission, cast(dict, proof["evidence"])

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
        thread, admission, evidence = self._receipt(turn, name, origin)
        if name == "use_connector_tool":
            if self.registered is None:
                raise ValueError("Registered watch unavailable")
            gateway, spec, command, registration = self.registered.resolve(turn, admission)
        else:
            gateway, spec, command, registration = self._direct(turn, name, admission)
        if command.thread_id != thread or command.tool_configuration_sha256 != spec.configuration_sha256:
            raise ValueError("Watch origin differs")
        gateway._validate_request_binding(command, spec)
        identity: dict = {"thread": thread, "admission": canonical_sha256(admission),
                    "mandate": self.authority.configuration_sha256, "pointer": pointer,
                    "gateway": gateway._config.base_url, "configuration": spec.configuration_sha256}
        pin: dict = {"action_name": name, "pointer": pointer}
        if name in {"use_vault_service", "use_connector_tool"}:
            pin["origin"] = thread
        if name == "use_vault_service":
            pin["sha256"], identity["public"], pin["request"] = self._public_pin(
                command, spec, admission, evidence, pointer)
        else:
            pin["sha256"] = _digest(evidence, pointer, command.arguments)
            if registration:
                identity["registration"] = registration
                pin["tool_id"] = registration["tool_id"]
        pin["binding_sha256"] = canonical_sha256(identity)
        return pin, gateway, command, admission, identity

    def _public_pin(self, command, spec, admission, proof, pointer):
        from eva.application.skill_sources import _specs

        # The host tool can also mutate services. Only translate a proven public
        # result into a GET. Never replay the original invocation on the timer.
        if (self.public is None or _specs().get(spec.configuration_sha256) != spec
                or spec.operation_kind != "invoke" or spec.execute_tool_name != "use_vault_service"
                or command.arguments != admission.get("action_arguments")
                or not isinstance(proof, dict) or proof.get("source") != "mcp_gateway_invocation_response"
                or proof.get("external_state_verified") is not False
                or proof.get("invocation_request_sha256") != _invocation_request_sha256(command)
                or proof.get("tool_configuration_sha256") != spec.configuration_sha256):
            raise ValueError("Expected a verified public connection")
        args, result = command.arguments, proof["observation"]
        sid = args["service_id"]
        params = json.loads(args["params_json"])
        query = params.get("query", {})
        allowed = {"connect_public": {"url", "query", "expect_keys"}, "request": {"query"},
                   "repair_public": {"query", "source_version", "field_map"}}
        if (args["operation"] not in allowed or set(params) - allowed[args["operation"]]
                or proof.get("observation_sha256") != canonical_sha256(result)
                or set(result) != {"ok", "status", "service_id", "data", "http_status", "expect_keys", "public_query_keys"}
                or result["ok"] is not True or result["status"] != "verified" or result["http_status"] != 200
                or result["service_id"] != sid or result["public_query_keys"] != sorted(query)
                or sorted(result["expect_keys"]) != sorted(result["data"])
                or (args["operation"] == "connect_public" and (
                    not params.get("url") or params.get("expect_keys") != result["expect_keys"]))):
            raise ValueError("Public source could not be verified")
        binding = self.public.pin(sid, query, result["data"], expected_url=params.get("url"))
        # Only the already validated public codes needed to re-read the source.
        request = {"service_id": sid, "operation": "request", "params_json": json.dumps({"query": query},
                   allow_nan=False, sort_keys=True, separators=(",", ":"))}
        return _select({"data": result["data"]}, pointer or "/data"), binding, request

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
            return _select({"data": data}, expected["pointer"] or "/data")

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

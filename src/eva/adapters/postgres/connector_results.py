"""Bounded views of captured MCP output on the existing operation timeline."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from dataclasses import asdict
import base64
import hashlib
import json

from eva.application.background_execution import background_execution_namespace
from eva.application.conversation import ConversationConflict
from eva.contracts.canonical_json import canonical_sha256
from eva.application.task_runtime import engine

# Existing readers import these schema names here, including legacy archives.
from eva.application.connector_receipts import (
    LEGACY_SOURCE_RESPONSE_FIELDS as LEGACY_SOURCE_RESPONSE_FIELDS,
    MODEL_INLINE_BOUND as MODEL_INLINE_BOUND,
    READER_PREFIX,
    SOURCE_RESPONSE_FIELDS,
    _legacy_selection_schema as _legacy_selection_schema,
    ancestor_action_presentation,
    encode_connector_result as _encoded,
    retained_action_body,
    retained_source_navigation,
    selection_schema as selection_schema,
    stored_result_manifest,
)

_BOUND = 65536
_TRANSPORT_BOUND = 2097152
_current = ContextVar("connector_result_capture", default=None)


class ConnectorSelectionError(ConversationConflict):
    """A local selection can be corrected without repeating an external action."""


@contextmanager
def result_capture(capture):
    token = _current.set(capture)
    try:
        yield
    finally:
        _current.reset(token)


def captured_call(command, phase, call):
    capture = _current.get()
    return call() if capture is None else capture.call(command, phase, call)


def check_capture_authority():
    """Recheck the owning request after discovery, immediately before dispatch."""
    from eva.application.cancellation import check_cancellation
    check_cancellation()
    capture = _current.get()
    if capture is not None:
        capture.authorize(capture.turn)
    check_cancellation()


def recovered_result(command, phase):
    capture = _current.get()
    if capture is None:
        return None
    identifier = canonical_sha256(capture._binding(command, phase))
    if not capture.timeline.events("connector-result:" + identifier):
        return None
    return json.loads(capture._bytes(identifier)[0])


def bounded_result(command, phase, output):
    if len(_encoded(output)) <= _BOUND:
        return output
    capture = _current.get()
    if capture is None:
        raise RuntimeError(f"MCP gateway {phase} result exceeds 65536 bytes; request a smaller result")
    return capture.manifest(command, phase, output)


def selection_owner(turn, namespace: str | None) -> str:
    """Same private binding for live readers and historical indexed selections."""
    return canonical_sha256({"tenant": turn.tenant_id, "installation": turn.installation_id,
        "principal": turn.principal_id, "conversation": turn.conversation_id,
        "message": turn.message_id, "audience": asdict(turn.audience), "execution": namespace})


def check_selection_slot(row, owner: str, expected_threads: dict[str, int]) -> None:
    """A local slot may hold a page or a rejected selection, never an external effect."""
    engine().connector_selection_slot(row, owner, expected_threads, READER_PREFIX)


class ConnectorResults:
    def __init__(self, timeline, turn, authorize):
        self.timeline, self.turn, self.authorize = timeline, turn, authorize
        self.owner = selection_owner(turn, background_execution_namespace(turn))

    def _binding(self, command, phase):
        return {"owner": self.owner, "operation": command.operation_id,
            "configuration": command.tool_configuration_sha256, "phase": phase,
            "tool": command.tool_name, "arguments": command.arguments}

    def _bytes(self, identifier):
        self.authorize(self.turn)
        thread = "connector-result:" + identifier
        self.timeline.load(thread)
        events = self.timeline.events(thread)
        raw, digest = engine().connector_capture_bytes(events, self.owner, identifier, _TRANSPORT_BOUND)
        binding = events[0].payload["data"]
        if "retained_source" in binding and raw != self._retained_bytes(binding["retained_source"]):
            raise ConversationConflict("stored result differs from retained action source")
        return raw, digest

    def _retained_bytes(self, source):
        """Recheck the original proof, not a new external observation."""
        from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
        from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
        if (not engine().connector_source_identity(source)
                or source.get("source_ingress_sha256") != canonical_sha256(
                    PostgresConversationJournal._ingress_data(self.turn))):
            raise ConversationConflict("retained read source is malformed")
        self.authorize(self.turn)
        events = self.timeline.events(source["thread_id"])
        if source["observation_key"] == "action_body":
            return self._retained_action_bytes(source, events)
        if not events or events[-1].event_type != "STATE_VERIFIED":
            raise ConversationConflict("retained read proof is absent")
        self.timeline.load(source["thread_id"])
        admission = events[0].payload["data"]
        from eva.providers.receipt_policies import retains_observation
        if (not retains_observation(admission.get("action_name"))
                or admission.get("execution_namespace") != background_execution_namespace(self.turn)
                or admission.get("action_call_id") != source["call_id"]):
            raise ConversationConflict("retained read namespace or call differs")
        port = object.__new__(PostgresExternalConversationTools)
        port._action_names = (admission["action_name"],)
        if source["thread_id"] != port._thread_id(self.turn, admission["action_name"], source["step_index"]):
            raise ConversationConflict("retained read thread differs")
        receipt = port._receipt(self.turn, events, source["step_index"], project=False)
        if not engine().connector_source_matches(source, receipt):
            raise ConversationConflict("retained read receipt or proof differs")
        return _encoded(receipt.output[source["observation_key"]])

    def _retained_action_bytes(self, source, events):
        from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
        from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
        if not events:
            raise ConversationConflict("retained action proof is absent")
        self.timeline.load(source["thread_id"])
        admission = events[0].payload["data"]
        name = admission.get("action_name")
        port = object.__new__(PostgresExternalConversationTools)
        port._action_names = (name,)
        if (source["thread_id"] != port._thread_id(self.turn, name, source["step_index"])
                or admission.get("step_index", 0) != source["step_index"]
                or admission.get("action_call_id") != source["call_id"]):
            raise ConversationConflict("retained action thread or call differs")
        if name == "use_connector_tool" and events[0].event_type == "CONNECTOR_SELECTION_ADMITTED":
            if (len(events) != 2 or events[-1].event_type != "CONNECTOR_SELECTION_COMPLETED"
                    or admission.get("owner") != self.owner):
                raise ConversationConflict("retained local selection differs")
            call = ConversationActionCall(source["call_id"], name, admission["action_arguments"])
            receipt = ConversationActionReceipt(call, events[-1].payload["data"]["receipt_output"])
            from eva.providers.mcp_discovery import _arguments
            reader, arguments = _arguments(call)
            if (receipt.output.get("status") != "verified"
                    or receipt.output.get("source") != "stored_connector_result"
                    or receipt.output.get("result") != self.read(reader, arguments)):
                raise ConversationConflict("retained local selection source differs")
        else:
            from eva.providers.receipt_policies import retains_action_body
            if (not retains_action_body(name)
                    or events[0].event_type != "TOOL_REQUEST_ADMITTED"
                    or events[-1].event_type != "STATE_VERIFIED"
                    or admission.get("execution_namespace") != background_execution_namespace(self.turn)):
                raise ConversationConflict("retained action namespace or proof differs")
            if name == "use_connector_tool":
                from eva.providers.mcp_discovery import _arguments
                reader, _ = _arguments(ConversationActionCall(
                    source["call_id"], name, admission["action_arguments"]))
                if reader.startswith(READER_PREFIX):
                    raise ConversationConflict("retained external action is a local reader")
            receipt = port._receipt(self.turn, events, source["step_index"], project=False)
        if not engine().connector_source_matches(source, receipt):
            raise ConversationConflict("retained action receipt or proof differs")
        return _encoded(retained_action_body(receipt))

    def _retained_manifest(self, receipt, thread_id, step_index, key):
        """Compare with the authorized original before storing or offering a reader."""
        from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
        body = key == "action_body"
        proof = receipt.output.get("proof") if body else receipt.output["proof"]
        source = {"thread_id": thread_id, "call_id": receipt.call.call_id,
            "step_index": step_index, "observation_key": key,
            "receipt_sha256": canonical_sha256(receipt.output),
            "proof_sha256": canonical_sha256(proof),
            "source_ingress_sha256": canonical_sha256(PostgresConversationJournal._ingress_data(self.turn))}
        raw = self._retained_bytes(source)
        if raw != _encoded(retained_action_body(receipt) if body else receipt.output[key]):
            raise ConversationConflict("retained action presentation differs" if body else "retained read presentation differs")
        binding = {"owner": self.owner, "operation": thread_id, "retained_source": source}
        output = json.loads(raw)
        self._store(binding, output)
        return source, self._manifest(canonical_sha256(binding), output)

    def retained_body_model_view(self, receipt, thread_id, *, step_index):
        source, manifest = self._retained_manifest(receipt, thread_id, step_index, "action_body")
        # Older bodies are reachable without repeating even a preview of content.
        manifest.update(preview="", preview_omitted=True)
        projection = {"contract": "EvaRetainedActionBodyModelView/v1", "source": source, "manifest": manifest}
        ancestor_action_presentation(receipt, projection)
        return projection

    def retained_model_view(self, receipt, thread_id, *, step_index, observation_key):
        if observation_key not in ("result", "inventory"):
            raise ConversationConflict("retained read source is malformed")
        source, manifest = self._retained_manifest(receipt, thread_id, step_index, observation_key)
        manifest["source_output_truncated"] = receipt.output[observation_key].get("truncated") is True
        manifest["source_response"] = {key: receipt.output[observation_key][key]
            for key in SOURCE_RESPONSE_FIELDS if key in receipt.output[observation_key]}
        navigation = retained_source_navigation(receipt.output[observation_key])
        if navigation is not None:
            manifest["source_navigation"] = navigation
        proof = receipt.output["proof"]
        reference = {"model_view_reference": "/" + observation_key,
            "observation_sha256": canonical_sha256(receipt.output[observation_key]),
            "durable_proof_sha256": source["proof_sha256"]}
        return {**receipt.output, observation_key: manifest,
                "proof": {**proof, "evidence": {**proof["evidence"], "observation": reference}},
                "model_projection": {"contract": "EvaRetainedActionModelView/v1",
                    "source_receipt_sha256": source["receipt_sha256"],
                    "source_proof_sha256": source["proof_sha256"],
                    "observation_key": observation_key}}

    def call(self, command, phase, call):
        self.authorize(self.turn)
        binding = self._binding(command, phase)
        identifier = canonical_sha256(binding)
        thread = "connector-result:" + identifier
        if self.timeline.events(thread):
            return json.loads(self._bytes(identifier)[0])
        state = self.timeline.create_thread(thread_id=thread, checkpoint_id=thread+":started",
            occurred_at=datetime.now(UTC).replace(microsecond=0), data=binding, event_type="CONNECTOR_CAPTURE_STARTED",
            phase="capture_started", operation_id=command.operation_id)
        output = call()
        self._store(binding, output, started_state=state)
        return output

    def _store(self, binding, output, *, started_state=None):
        self.authorize(self.turn)
        identifier = canonical_sha256(binding)
        thread = "connector-result:" + identifier
        if self.timeline.events(thread) and started_state is None:
            if self._bytes(identifier)[0] != _encoded(output):
                raise ConversationConflict("captured result differs from retained bytes")
            return
        raw = _encoded(output)
        if len(raw) > _TRANSPORT_BOUND:
            raise ConversationConflict("connector result exceeds existing transport bound")
        # The started capture also makes an interrupted copy fail closed.
        if started_state is not None:
            state = started_state
        elif not self.timeline.events(thread):
            state = self.timeline.create_thread(thread_id=thread, checkpoint_id=thread+":started",
                occurred_at=datetime.now(UTC).replace(microsecond=0), data=binding,
                event_type="CONNECTOR_CAPTURE_STARTED", phase="capture_started",
                operation_id=binding["operation"])
        else:
            state = self.timeline.load(thread)
        # Each existing timeline event remains smaller than the model-result cap.
        for index, offset in enumerate(range(0, len(raw), 32768)):
            state = self.timeline.transition(thread_id=thread, expected_revision=state.revision,
                checkpoint_id=thread+":chunk:"+str(index), phase="capturing", status="active",
                event_type="CONNECTOR_CAPTURE_CHUNK", occurred_at=datetime.now(UTC).replace(microsecond=0),
                operation_id=binding["operation"],
                data={"index": index, "bytes": base64.b64encode(raw[offset:offset+32768]).decode()})
        self.timeline.transition(thread_id=thread, expected_revision=state.revision,
            checkpoint_id=thread+":sealed", phase="captured", status="completed",
            event_type="CONNECTOR_CAPTURE_SEALED", occurred_at=datetime.now(UTC).replace(microsecond=0),
            operation_id=binding["operation"],
            data={"length": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})

    def manifest(self, command, phase, output):
        identifier = canonical_sha256(self._binding(command, phase))
        return self._manifest(identifier, output)

    def _manifest(self, identifier, output):
        raw, digest = self._bytes(identifier)
        if raw != _encoded(output):
            raise ConversationConflict("captured connector result differs from returned output")
        return stored_result_manifest(identifier, output, raw, digest)

    def read_recorded(self, reader, arguments, call_id):
        """Persist exactly the bounded page delivered by a successful local read."""
        output = self.read(reader, arguments)
        self.authorize(self.turn)
        binding = {"owner": self.owner, "call_id": call_id}
        thread = "connector-selection:" + canonical_sha256(binding)
        data = {**binding, "reader": reader, "arguments": arguments,
                "output": output, "output_sha256": hashlib.sha256(_encoded(output)).hexdigest()}
        if len(_encoded(data)) > _BOUND:
            raise ConnectorSelectionError("stored connector selection receipt exceeds bound; reduce limit")
        existing = self.timeline.events(thread)
        if existing:
            if len(existing) != 1 or existing[0].event_type != "CONNECTOR_SELECTION_READ" or existing[0].payload["data"] != data:
                raise ConversationConflict("stored connector selection call differs")
        else:
            self.timeline.create_thread(thread_id=thread, checkpoint_id=thread + ":read",
                occurred_at=datetime.now(UTC).replace(microsecond=0), data=data,
                event_type="CONNECTOR_SELECTION_READ", phase="selection_read", operation_id=thread)
        return output

    def read(self, reader, arguments):
        reference = engine().connector_reader_parts(reader, READER_PREFIX)
        if reference is None:
            raise ConnectorSelectionError("stored connector result reference is malformed; copy the exact tool_id from the offered reader without shortening or rewriting it")
        batched, selections = engine().stored_selections(arguments)
        raw, digest = self._bytes(reference[0])
        if digest != reference[1]:
            raise ConversationConflict("stored connector result reference hash differs")
        result = engine().stored_pages(json.loads(raw), selections, batched, digest, len(raw), _encoded)
        if len(_encoded(result)) > _BOUND:
            raise ConnectorSelectionError("stored connector page output exceeds bound; reduce limits")
        return result

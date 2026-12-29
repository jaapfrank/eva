"""Bounded views of captured MCP output on the existing operation timeline."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from dataclasses import asdict
import base64
import hashlib
import json
import re

from eva.application.background_execution import background_execution_namespace
from eva.application.conversation import ConversationConflict
from eva.contracts.canonical_json import canonical_sha256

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
    from eva.application.connector_receipts import CONNECTOR_ACTION_NAME, parse_connector_arguments
    from eva.application.conversation import ConversationActionCall
    data = row["payload"]["data"]
    thread = row["thread_id"]
    step = data.get("step_index")
    if (type(step) is not int or expected_threads.get(thread) != step or data.get("owner") != owner
            or data.get("action_name") != CONNECTOR_ACTION_NAME or not isinstance(data.get("action_call_id"), str)
            or not isinstance(data.get("action_arguments"), dict)
            or row["operation_id"] != thread.removeprefix("tool:")
            or row["current_operation"] != row["operation_id"]):
        raise ConversationConflict("stored selection slot binding differs")
    reader, _ = parse_connector_arguments(ConversationActionCall(
        data["action_call_id"], CONNECTOR_ACTION_NAME, data["action_arguments"]))
    if not reader.startswith(READER_PREFIX):
        raise ConversationConflict("stored selection reader differs")
    if (row["revision"], row["phase"], row["status"]) == (1, "selection_admitted", "active"):
        # Occupied, NOT completed. Only pending() can recover this exact local
        # reader under current authorization and the existing dispatch budget.
        return
    final = row["final_payload"]
    if ((row["revision"], row["phase"], row["status"]) != (2, "selection_completed", "completed")
            or row["final_type"] != "CONNECTOR_SELECTION_COMPLETED" or not isinstance(final, dict)
            or canonical_sha256(final) != bytes(row["final_sha256"]).hex()):
        raise ConversationConflict("stored selection completion differs")
    output = final["data"].get("receipt_output")
    if (not isinstance(output, dict) or output.get("source") != "stored_connector_result"
            or output.get("external_state_verified") is not False
            or output.get("status") not in ("verified", "selection_invalid")):
        raise ConversationConflict("stored selection receipt differs")
    if output["status"] == "verified":
        result = output.get("result")
        if not isinstance(result, dict) or result.get("external_state_verified") is not False:
            raise ConversationConflict("stored selection lacks a local page")


class ConnectorResults:
    def __init__(self, timeline, turn, authorize):
        self.timeline, self.turn, self.authorize = timeline, turn, authorize
        self.owner = selection_owner(turn, background_execution_namespace(turn))

    def _binding(self, command, phase):
        return {"owner": self.owner, "operation": command.operation_id,
            "configuration": command.tool_configuration_sha256, "phase": phase,
            "tool": command.tool_name, "arguments": command.arguments}

    def _events(self, identifier):
        self.authorize(self.turn)
        thread = "connector-result:" + identifier
        self.timeline.load(thread)
        events = self.timeline.events(thread)
        if not events or events[0].event_type != "CONNECTOR_CAPTURE_STARTED":
            raise ConversationConflict("stored connector result is absent")
        binding = events[0].payload["data"]
        if binding.get("owner") != self.owner or canonical_sha256(binding) != identifier:
            raise ConversationConflict("stored connector result owner or request differs")
        return events

    def _bytes(self, identifier):
        events = self._events(identifier)
        if events[-1].event_type != "CONNECTOR_CAPTURE_SEALED":
            raise ConversationConflict("connector outcome uncertain; automatic invocation replay refused")
        parts = []
        for index, event in enumerate(events[1:-1]):
            data = event.payload["data"]
            if event.event_type != "CONNECTOR_CAPTURE_CHUNK" or data.get("index") != index:
                raise ConversationConflict("stored connector result chunks differ")
            parts.append(base64.b64decode(data["bytes"], validate=True))
        raw = b"".join(parts)
        seal = events[-1].payload["data"]
        if (len(raw) != seal.get("length") or len(raw) > _TRANSPORT_BOUND
                or hashlib.sha256(raw).hexdigest() != seal.get("sha256")):
            raise ConversationConflict("stored connector result hash differs")
        binding = events[0].payload["data"]
        if "retained_source" in binding and raw != self._retained_bytes(binding["retained_source"]):
            raise ConversationConflict("stored result differs from retained action source")
        return raw, seal["sha256"]

    def _retained_bytes(self, source):
        """Recheck the original proof, not a new external observation."""
        from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
        from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
        if (not isinstance(source, dict) or set(source) != {
                "thread_id", "call_id", "step_index", "observation_key", "receipt_sha256", "proof_sha256",
                "source_ingress_sha256"}
                or type(source.get("step_index")) is not int or source["step_index"] < 0
                or source.get("observation_key") not in {"result", "inventory", "action_body"}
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
        proof = receipt.output.get("proof")
        evidence = proof.get("evidence") if isinstance(proof, dict) else None
        observation = receipt.output.get(source["observation_key"])
        if (canonical_sha256(receipt.output) != source["receipt_sha256"]
                or canonical_sha256(proof) != source["proof_sha256"]
                or not isinstance(observation, dict)
                or not isinstance(evidence, dict) or evidence.get("observation") != observation):
            raise ConversationConflict("retained read receipt or proof differs")
        return _encoded(observation)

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
            if (len(events) != 2 or events[0].event_type != "CONNECTOR_SELECTION_ADMITTED"
                    or events[-1].event_type != "CONNECTOR_SELECTION_COMPLETED"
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
        if (receipt.output.get("status") != "verified"
                or canonical_sha256(receipt.output) != source["receipt_sha256"]
                or canonical_sha256(receipt.output.get("proof")) != source["proof_sha256"]):
            raise ConversationConflict("retained action receipt or proof differs")
        return _encoded(retained_action_body(receipt))

    def retained_body_model_view(self, receipt, thread_id, *, step_index):
        from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
        source = {"thread_id": thread_id, "call_id": receipt.call.call_id,
            "step_index": step_index, "observation_key": "action_body",
            "receipt_sha256": canonical_sha256(receipt.output),
            "proof_sha256": canonical_sha256(receipt.output.get("proof")),
            "source_ingress_sha256": canonical_sha256(PostgresConversationJournal._ingress_data(self.turn))}
        raw = self._retained_bytes(source)
        if raw != _encoded(retained_action_body(receipt)):
            raise ConversationConflict("retained action presentation differs")
        binding = {"owner": self.owner, "operation": thread_id, "retained_source": source}
        output = json.loads(raw)
        self._store(binding, output)
        manifest = self._manifest(canonical_sha256(binding), output)
        # Older bodies are reachable without repeating even a preview of content.
        manifest.update(preview="", preview_omitted=True)
        projection = {"contract": "EvaRetainedActionBodyModelView/v1", "source": source, "manifest": manifest}
        ancestor_action_presentation(receipt, projection)
        return projection

    def retained_model_view(self, receipt, thread_id, *, step_index, observation_key):
        from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
        source = {"thread_id": thread_id, "call_id": receipt.call.call_id,
                  "step_index": step_index, "observation_key": observation_key,
                  "receipt_sha256": canonical_sha256(receipt.output),
                  "proof_sha256": canonical_sha256(receipt.output["proof"]),
                  "source_ingress_sha256": canonical_sha256(PostgresConversationJournal._ingress_data(self.turn))}
        # Compare the caller's raw output with the actual retained observation
        # before making any capture or offering a reader.
        raw = self._retained_bytes(source)
        if raw != _encoded(receipt.output[observation_key]):
            raise ConversationConflict("retained read presentation differs")
        binding = {"owner": self.owner, "operation": thread_id,
                   "retained_source": source}
        output = json.loads(raw)
        self._store(binding, output)
        # Use the same manifest/reader; its key binds the exact retained source.
        identifier = canonical_sha256(binding)
        manifest = self._manifest(identifier, output)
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
        match = re.fullmatch(re.escape(READER_PREFIX)+r"([0-9a-f]{64}):([0-9a-f]{64})", reader)
        if not match:
            raise ConnectorSelectionError("stored connector result reference is malformed; copy the exact tool_id from the offered reader without shortening or rewriting it")
        batched = isinstance(arguments, dict) and set(arguments) == {"selections"}
        selections = arguments["selections"] if batched else [arguments]
        if not isinstance(selections, list) or not 1 <= len(selections) <= 8:
            raise ConnectorSelectionError("stored connector batch requires 1..8 selections")
        for selection in selections:
            self._validate_selection(selection)
        if sum(selection["limit"] for selection in selections) > 8192:
            raise ConnectorSelectionError("stored connector combined selection limits exceed 8192 characters")
        raw, digest = self._bytes(match[1])
        if digest != match[2]:
            raise ConversationConflict("stored connector result reference hash differs")
        document = json.loads(raw)
        pages = [self._select(document, selection, digest, len(raw)) for selection in selections]
        result = ({"contract": "EvaStoredConnectorPages/v1", "sha256": digest,
                   "byte_length": len(raw), "pages": pages,
                   "selected_characters": sum(len(page["text"]) for page in pages),
                   "external_state_verified": False} if batched else pages[0])
        if len(_encoded(result)) > _BOUND:
            raise ConnectorSelectionError("stored connector page output exceeds bound; reduce limits")
        return result

    @staticmethod
    def _validate_selection(arguments):
        if (not isinstance(arguments, dict)
                or set(arguments) not in ({"pointer", "offset", "limit", "query"},
                    {"pointer", "offset", "limit", "query", "json_filter"})):
            raise ConnectorSelectionError("stored connector selection is invalid")
        pointer, offset, limit, query = (arguments[k] for k in ("pointer", "offset", "limit", "query"))
        if (not isinstance(pointer, str) or len(pointer) > 2048 or (pointer and not pointer.startswith("/"))
                or type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 8192
                or (query is not None and (not isinstance(query, str) or not 1 <= len(query) <= 256))):
            raise ConnectorSelectionError("stored connector selection bounds are invalid")
        if "json_filter" in arguments:
            selection = arguments["json_filter"]
            if (not isinstance(selection, dict) or set(selection) != {"field", "equals"}
                    or not isinstance(selection["field"], str) or len(selection["field"]) > 2048
                    or (selection["field"] and not selection["field"].startswith("/"))
                    or type(selection["equals"]) not in (str, int, bool, type(None))
                    or (isinstance(selection["equals"], str) and len(selection["equals"]) > 256)):
                raise ConnectorSelectionError("stored connector JSON filter is invalid")

    @staticmethod
    def _select(document, arguments, digest, byte_length):
        pointer, offset, limit, query = (arguments[k] for k in ("pointer", "offset", "limit", "query"))
        value = document
        try:
            for part in ([] if not pointer else pointer[1:].split("/")):
                key = part.replace("~1", "/").replace("~0", "~")
                value = value[int(key)] if isinstance(value, list) and key.isdecimal() else value[key]
        except (KeyError, IndexError, TypeError, ValueError):
            raise ConnectorSelectionError("stored connector JSON pointer is absent") from None
        filter_metadata = {}
        if "json_filter" in arguments:
            selection = arguments["json_filter"]
            decoded = isinstance(value, str)
            if decoded:
                try:
                    value = json.loads(value)
                except ValueError:
                    raise ConnectorSelectionError("stored connector filter requires valid JSON text") from None
            if not isinstance(value, list):
                raise ConnectorSelectionError("stored connector filter requires a JSON array")
            source_items = len(value)
            matches = []
            for item in value:
                field = item
                try:
                    for part in ([] if not selection["field"] else selection["field"][1:].split("/")):
                        key = part.replace("~1", "/").replace("~0", "~")
                        field = field[int(key)] if isinstance(field, list) and key.isdecimal() else field[key]
                except (KeyError, IndexError, TypeError, ValueError):
                    continue
                # JSON booleans and numbers are distinct, unlike Python equality.
                if type(field) is type(selection["equals"]) and field == selection["equals"]:
                    matches.append(item)
            value = matches
            filter_metadata = {"json_filter": dict(selection), "decoded_json": decoded,
                               "source_items": source_items, "matched_items": len(matches)}
        if filter_metadata:
            try:
                # Decoded source floats stay JSON text, outside durable typed fields.
                text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":"), allow_nan=False)
            except ValueError:
                raise ConnectorSelectionError("stored connector filter contains invalid JSON numbers") from None
        else:
            text = value if isinstance(value, str) else _encoded(value).decode()
        selected = text.find(query, offset) if query is not None else min(offset, len(text))
        found = selected >= 0
        start = selected if found else len(text)
        page = text[start:start+limit]
        next_offset = start + len(page)
        result = {"contract": "EvaStoredConnectorPage/v1", "sha256": digest, "byte_length": byte_length,
            "pointer": pointer, "offset": start, "next_offset": next_offset,
            "selection_length": len(text), "found": found, "text": page,
            "has_more": found and next_offset < len(text), "external_state_verified": False}
        result.update(filter_metadata)
        return result

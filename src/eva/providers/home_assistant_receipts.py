"""Pure interpretation of retained Home Assistant receipts, independent of enablement.

Loading this module grants no tool access and performs no external calls. Installed
but disabled providers can still interpret immutable history. Without this module,
callers keep the literal original receipt instead of inventing a replacement.
"""
from __future__ import annotations

import hashlib
import re

from eva.adapters.local_tokenizer import native_text
from eva.contracts.canonical_json import canonical_json_bytes


STATE_PREFIX = "/api/states/"
STATE_RESOURCE = re.compile(re.escape(STATE_PREFIX) + r"[a-z_]+\.[a-z0-9_]{1,140}")
BINARY_SERVICE = re.compile(r"/api/services/([a-z_]+)/(turn_on|turn_off)")
CALENDAR_EVENTS = "/api/services/calendar/get_events?return_response"
CALENDAR_CREATE = "/api/services/calendar/create_event"
SET_TEMPERATURE = "/api/services/climate/set_temperature"
SET_HVAC_MODE = "/api/services/climate/set_hvac_mode"
SET_VOLUME = "/api/services/media_player/volume_set"
OBSERVATION_ACTION_NAMES = frozenset({"home_assistant_request", "read_home_assistant_inventory"})


def receipt_presentation(receipt, view):
    from eva.application.connector_receipts import (
        encode_connector_result as _encoded, READER_PREFIX, SOURCE_RESPONSE_FIELDS, LEGACY_SOURCE_RESPONSE_FIELDS,
        retained_source_navigation,
    )
    output = receipt.output
    metadata = view.get("model_projection")
    proof = output.get("proof")
    key = metadata.get("observation_key") if isinstance(metadata, dict) else None
    if not isinstance(key, str) or key not in {"result", "inventory"}:
        raise ValueError("retained action model projection is invalid")
    observation = output.get(key)
    manifest = view.get(key)
    if (output.get("contract") != "EvaConversationActionReceipt/v1"
            or output.get("durable") is not True or output.get("status") != "verified"
            or receipt.call.name not in {"home_assistant_request", "read_home_assistant_inventory"}
            or not isinstance(proof, dict) or not isinstance(observation, dict)
            or proof.get("evidence", {}).get("observation") != observation
            or not isinstance(manifest, dict)
            or manifest.get("contract") != "EvaStoredConnectorResult/v1"
            or manifest.get("stored_complete") is not True
            or manifest.get("external_state_verified") is not False
            or manifest.get("sha256") != hashlib.sha256(_encoded(observation)).hexdigest()
            or manifest.get("byte_length") != len(_encoded(observation))
            or manifest.get("source_output_truncated") != (observation.get("truncated") is True)
            or manifest.get("source_response") not in (
                {key: observation[key] for key in SOURCE_RESPONSE_FIELDS if key in observation},
                {key: observation[key] for key in LEGACY_SOURCE_RESPONSE_FIELDS if key in observation},
            )
            or ("source_navigation" in manifest and (
                retained_source_navigation(observation) is None
                or manifest["source_navigation"] != retained_source_navigation(observation)))
            or not isinstance(manifest.get("reader"), dict)
            or manifest["reader"].get("action") != "use_connector_tool"
            or not str(manifest["reader"].get("tool_id", "")).startswith(READER_PREFIX)):
        raise ValueError("retained action model projection is invalid")
    expected_metadata = {"contract": "EvaRetainedActionModelView/v1",
        "source_receipt_sha256": hashlib.sha256(canonical_json_bytes(output)).hexdigest(),
        "source_proof_sha256": hashlib.sha256(canonical_json_bytes(proof)).hexdigest(),
        "observation_key": key}
    reference = {"model_view_reference": "/" + key,
        "observation_sha256": hashlib.sha256(canonical_json_bytes(observation)).hexdigest(),
        "durable_proof_sha256": expected_metadata["source_proof_sha256"]}
    expected = {**output, key: manifest,
        "proof": {**proof, "evidence": {**proof["evidence"], "observation": reference}},
        "model_projection": expected_metadata}
    if view != expected or len(canonical_json_bytes(view)) >= len(canonical_json_bytes(output)):
        raise ValueError("retained action model projection differs from original receipt")
    return view


def checkpoint_source_read(receipt):
    """Return the proven observation key and source metadata, or decline it."""
    from eva.application.connector_receipts import SOURCE_RESPONSE_FIELDS
    return native_text().ha_receipt_checkpoint(receipt, (
        *SOURCE_RESPONSE_FIELDS, "missing", "coverage", "requested",
        "configurations_read", "configurations_requested"))


def historical_read_error_proof(admission, terminal_event_type):
    """Classify exact old read admissions; never retry work or infer success."""
    action_name = admission.get("action_name")
    arguments = admission.get("action_arguments")
    receipt_output = admission.get("receipt_output")
    proof = None
    # Retained household reads from older releases can end before dispatch
    # without a typed proof. The admitted host tool is read-only; authorize
    # every fresh choice normally and never turn the old failure into success.
    if (proof is None and terminal_event_type == "RECOVERY_FAILED"
            and action_name == "read_home_assistant_inventory"
            and receipt_output.get("provider") == "home_assistant"
            and admission.get("request_tool_name") == action_name
            and admission.get("request_arguments") == arguments
            and admission.get("request_expected_proof") == arguments
            and admission.get("observation_output_key") == "inventory"):
        from eva.adapters.connectors.home_assistant_admin import HomeAssistantHouseholdTool
        HomeAssistantHouseholdTool._validate(arguments)
        proof = {"evidence": {"source": "home_assistant_inventory_read_error",
            "operation_kind": "read", "classification": "historical_host_admission",
            "error": {"messages": ["The earlier household read failed; its recorded cause is unknown. Obtain a fresh observation before completing this assignment."]}}}
    api_read = admission.get("request_tool_name") == "home_assistant.api.request"
    if admission.get("request_tool_name") == "home_assistant.api.protect_thumbnail":
        from eva.adapters.connectors.home_assistant_api import _thumbnail_request
        api_read = isinstance(arguments, dict) and _thumbnail_request(arguments)
    # A failed REST GET remains a failed read, not an uncertain mutation.
    # Preserve its terminal event and let the currently authorized worker
    # choose a fresh indexed read. Never infer a result from its old dispatch.
    if (proof is None and terminal_event_type in {
                "RECOVERY_FAILED", "STATE_VERIFICATION_TIMED_OUT"}
            and action_name == "home_assistant_request"
            and arguments.get("transport") == "rest"
            and arguments.get("method") == "GET"
            and arguments.get("body_json") == ""
            and api_read
            and admission.get("request_arguments") == arguments
            and admission.get("request_expected_proof") == {}
            and admission.get("observation_output_key") == "result"
            and receipt_output == {"operation_kind": "invoke", "external_state_verified": False}
            and re.fullmatch(r"[0-9a-f]{64}", str(admission.get("request_tool_configuration_sha256", "")))):
        proof = {"evidence": {"source": "home_assistant_api_read_error",
            "operation_kind": "read", "classification": "historical_host_admission",
            "error": {"messages": ["The earlier REST GET has no verified result. Its failure remains recorded. Choose a fresh permitted read if this assignment still needs that information; no old write is retried."]}}}
    return proof


def recoverable_read_error(status, evidence):
    return native_text().ha_receipt_recoverable(status, evidence)


def retained_source_observation(action_name, arguments):
    """Classify a historical read even if it failed or returned partial data."""
    return native_text().ha_receipt_observation(action_name, arguments)


def state_read_arguments(target: str):
    """Build the exact inverse of a state read without resolving names or sending requests."""
    return native_text().ha_receipt_state_args(target)


def state_read_target(arguments) -> str | None:
    """Extract only the exact entity of a single REST state GET."""
    return native_text().ha_receipt_state_target(arguments)


def retained_source_attention_selectors(action_name, arguments, observation):
    """Only IDs from the actual read target or page."""
    return native_text().ha_receipt_selectors(action_name, arguments, observation)


def rest_change_verified(receipts) -> bool | None:
    """Use the same pure readback check in the foreground and the worker."""
    from eva.adapters.connectors.home_assistant_completion import rest_change_verified as check
    return check(receipts)


def write_readback_arguments(receipt):
    """Only a successful durable dispatch with the matching host observation."""
    from eva.adapters.connectors.home_assistant_completion import exact_readback_path
    return native_text().ha_receipt_dispatch(receipt, exact_readback_path)

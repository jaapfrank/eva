"""Bind local calculations to verified public service reads in this turn."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from functools import lru_cache

from eva.application.connector_receipts import parse_connector_arguments
from eva.application.conversation import ConversationConflict
from eva.contracts.canonical_json import canonical_sha256

_BUILD = "build_and_run_capability"
_REPAIR = "aide2_zelfontwikkeling_en_herstel"
_VAULT = "use_vault_service"
_HEX = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class SkillGap:
    reason: str
    retry_safe: bool


@lru_cache(maxsize=1)
def _specs():
    # Build the same sealed local schemas as the appliance. No connector or account access.
    from eva.operations.mcp_plugins.catalog import build_appliance_gateway_catalog
    from eva.providers.mcp_gateway import parse_mcp_gateway_catalog

    return {s.configuration_sha256: s for s in parse_mcp_gateway_catalog(
        json.dumps(build_appliance_gateway_catalog())) if s.descriptor.name in (_BUILD, _REPAIR, _VAULT)}


def _request(call):
    if call.name in (_BUILD, _REPAIR, _VAULT):
        return call.name, call.arguments, "", None
    if call.name != "use_connector_tool":
        return None
    token = call.arguments.get("tool_id")
    if not isinstance(token, str):
        return None
    connector, _, digest = token.rpartition(":")
    if (not re.fullmatch(r"configured-catalog-[a-f0-9]{32}", connector)
            or not _HEX.fullmatch(digest)):
        return None
    spec = _specs().get(digest)
    if not spec:
        return None
    try:
        _, args = parse_connector_arguments(call)
    except ConversationConflict:
        args = {}
    return spec.descriptor.name, args, connector, spec


def _trusted_result(receipt, connector, spec):
    output = receipt.output
    if output.get("status") != "verified" or output.get("operation_kind", "invoke") != "invoke":
        return None
    result = output.get("result")
    if not isinstance(result, dict) or result.get("truncated"):
        return None
    if spec is not None:
        token = f"{connector}:{spec.configuration_sha256}"
        if (receipt.call.arguments.get("tool_id") != token or output.get("tool_id") != token
                or output.get("connector_id") != connector):
            return None
    elif ("proof" in output or "transport" in output or "tool_configuration_sha256" in output
          or "catalog_sha256" in output or output.get("durable") is True):
        # Durable direct calls have the same invocation proof as the nested MCP route.
        spec = _specs().get(str(output.get("tool_configuration_sha256")))
        if spec is None or spec.descriptor.name != receipt.call.name:
            return None
    else:
        return result  # A direct in-process host receipt has no MCP envelope.
    proof = output.get("proof")
    evidence = proof.get("evidence") if isinstance(proof, dict) else None
    if (output.get("operation_kind") != "invoke" or output.get("external_state_verified") is not False
            or output.get("catalog_sha256") != spec.execute_catalog_sha256
            or output.get("tool_configuration_sha256") != spec.configuration_sha256
            or not isinstance(evidence, dict) or evidence.get("tool_configuration_sha256") != spec.configuration_sha256
            or evidence.get("source") != "mcp_gateway_invocation_response"
            or evidence.get("external_state_verified") is not False or evidence.get("observation") != result):
        return None
    if output.get("durable") is True and (output.get("transport") != "mcp_gateway"
            or not _HEX.fullmatch(str(evidence.get("invocation_request_sha256", "")))):
        return None
    try:
        if evidence.get("observation_sha256") == canonical_sha256(result):
            return result
    except (TypeError, ValueError, RecursionError):
        return None
    return None


def _sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _json(raw):
    from eva.operations.mcp_plugins.skill_evaluation import _unique

    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, TypeError, RecursionError):
        return None


def _fingerprint(value):
    from eva.operations.mcp_plugins.skill_evaluation import _json as encode

    try:
        return _sha(encode(value))
    except (ValueError, TypeError, RecursionError):
        return None


def _operation(args):
    # Match VaultServicesMixin.execute_service, including case and surrounding whitespace.
    return str(args.get("operation") or "").strip().lower()


def _public_key(args, connector):
    sid = args.get("service_id")
    if (not isinstance(sid, str) or not re.fullmatch(r"public_[a-z][a-z0-9_-]{1,54}", sid)
            or _operation(args) not in ("request", "connect_public", "repair_public")):
        return None
    params = _json(args.get("params_json"))
    if not isinstance(params, dict) or not isinstance(params.get("query", {}), dict):
        return None
    return connector, sid, _fingerprint(params.get("query", {}))


def _verified_data(result, sid):
    if (not result or result.get("ok") is not True or result.get("status") != "verified"
            or result.get("service_id") != sid or result.get("http_status") != 200):
        return None
    fields, data = result.get("expect_keys"), result.get("data")
    if (not isinstance(fields, list) or not all(isinstance(k, str) for k in fields)
            or not isinstance(data, dict) or not data or data.keys() != set(fields)):
        return None
    return {k: _fingerprint(v) for k, v in data.items()}


def calculation_target(call):
    request = _request(call)
    if request and request[0] == _BUILD and request[1].get("action") in ("run", "create_or_update"):
        return request[2], request[1].get("capability_id")
    return None


class PublicReads:
    """Reconstruct public reads from this turn's verified receipts, including on resume."""

    def __init__(self):
        self.missing = {}
        self.current = {}
        self.retry_url = {}
        self.attempted = set()
        self.invalid = False

    def observe(self, request, receipt):
        name, args, connector, spec = request
        if name != _VAULT:
            if name == _BUILD and not self.permits(request):
                self.invalid = True
            return
        key = _public_key(args, connector)
        if key is None:
            return
        result = _trusted_result(receipt, connector, spec)
        data = _verified_data(result, key[1])
        if key in self.retry_url:
            permitted = self.permits(request)
            self.retry_url.pop(key)
            if not permitted:
                self.invalid = True
                return
            if data:
                self.current[key] = data
                self.missing.pop(key, None)
                return
        if data and (key not in self.missing or self.permits(request)):
            self.current[key] = data
            self.missing.pop(key, None)
            return
        status = (result or {}).get("status")
        # The host explicitly rejected an initial public GET. Allow the model
        # one correction on this exact endpoint, never a new service or a
        # credentialed request. Missing evidence or uncertain effects stay closed.
        if (result and status == "invalid_public_connection" and result.get("ok") is False
                and _operation(args) == "connect_public" and key not in self.attempted
                and key not in self.current and not self.missing
                and result.get("retry_safe") is not False and not result.get("interrupted")):
            params = _json(args["params_json"])
            url = params.get("url") if isinstance(params, dict) else None
            if isinstance(url, str) and url.startswith("https://"):
                self.attempted.add(key)
                self.retry_url[key] = url
        if result and status == "public_schema_changed" and result.get("service_id") == key[1]:
            version = result.get("source_version")
            if isinstance(version, str) and re.fullmatch(r"[a-f0-9]{20}", version):
                self.missing[key] = version
                self.current.pop(key, None)
                return
        # A failed read cannot be cleared by a catalog, an unrelated service or a calculation.
        self.missing[key] = None
        self.current.pop(key, None)

    def gap(self):
        if not self.invalid and self.retry_url and self.retry_url.keys() == self.missing.keys():
            return SkillGap("public_connection_retry", True)
        if self.invalid or (self.missing and not all(self.missing.values())):
            return SkillGap("public_source_unverified", False)
        if self.missing:
            return SkillGap("public_schema_changed", True)
        return None

    def permits(self, request):
        name, args, connector, _ = request
        if self.invalid:
            return False
        if self.missing:
            if name != _VAULT:
                return name == _BUILD and args.get("action") in ("list", "inspect")
            if _operation(args) == "list_public":
                return True
            key = _public_key(args, connector)
            version = self.missing.get(key)
            params = _json(args.get("params_json"))
            if key in self.retry_url:
                return bool(_operation(args) == "connect_public" and isinstance(params, dict)
                            and set(params) <= {"url", "query", "expect_keys"}
                            and params.get("url") == self.retry_url[key])
            return bool(version and _operation(args) == "repair_public"
                        and isinstance(params, dict) and params.get("source_version") == version)
        if name != _BUILD or args.get("action") not in ("run", "create_or_update") or not self.current:
            return True
        # Bind like-named inputs only. Additional user-supplied parameters are independent.
        from eva.operations.mcp_plugins.common import canonical_safe_value
        params = _json(args.get("params_json"))
        if not isinstance(params, dict):
            return False
        for field, value in params.items():
            supplied = {row[field] for key, row in self.current.items() if key[0] == connector and field in row}
            if supplied and _fingerprint(canonical_safe_value(value)) not in supplied:
                return False
        return True

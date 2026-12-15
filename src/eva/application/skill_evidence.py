"""Verify the existing local skill lifecycle, never infer success from a provider's prose."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from functools import lru_cache

from eva.application.connector_receipts import parse_connector_arguments
from eva.application.conversation import ConversationConflict
from eva.contracts.canonical_json import canonical_sha256

_BUILD = "build_and_run_capability"
_REPAIR = "aide2_zelfontwikkeling_en_herstel"
_EVOLVE = "evolueer_vaardigheid"
_HEX = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class SkillGap:
    reason: str
    retry_safe: bool


@dataclass(frozen=True)
class _Pending:
    gap: SkillGap
    inputs: str | None
    code: str | None = None
    required_checks: frozenset[str] = frozenset()


@lru_cache(maxsize=1)
def _specs():
    # Build the same sealed local schemas as the appliance. No connector or account access.
    from eva.operations.mcp_plugins.catalog import build_appliance_gateway_catalog
    from eva.providers.mcp_gateway import parse_mcp_gateway_catalog

    return {s.configuration_sha256: s for s in parse_mcp_gateway_catalog(
        json.dumps(build_appliance_gateway_catalog())) if s.descriptor.name in (_BUILD, _REPAIR)}


def _request(call):
    if call.name in (_BUILD, _REPAIR):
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


def _inputs(args):
    """Match the actual request across a repair without retaining any personal values."""
    params = _json(args.get("params_json"))
    if not isinstance(params, dict):
        return None, None
    cases = params.pop("_checks", None)
    if (not params and args.get("action") != "run") or "_expect" in params or "_expect_keys" in params:
        return None, cases
    return _fingerprint(params), cases


def _identity(args, name):
    from eva.operations.mcp_plugins.common import slugify_id

    raw = args.get("capability_id" if name == _BUILD else "doel_pad_of_id")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return slugify_id(raw, fallback="eigen_vaardigheid" if name == _BUILD else "aide2_skill")


def _checks(name, args):
    """The journal is the source of truth, including on resume. Never persist another copy."""
    from eva.operations.mcp_plugins.skill_evaluation import exact_checks

    cases = _json(args.get("test_cases_of_pytest")) if name == _REPAIR else _inputs(args)[1]
    if not isinstance(cases, list) or not exact_checks(cases):
        return frozenset()
    # Full cases bind both the synthetic input and the complete expected answer.
    return frozenset(_fingerprint(case) for case in cases)


def _suite(result, cases):
    from eva.operations.mcp_plugins.skill_evaluation import exact_checks

    passed = result.get("passed_cases")
    total = result.get("total_cases")
    return (type(passed) is int and type(total) is int and passed == total
            and exact_checks(cases) and len({_fingerprint(case) for case in cases}) <= total <= 12
            and isinstance(result.get("suite_sha256"), str) and _HEX.fullmatch(result["suite_sha256"]) is not None)


def _pure_code(code):
    from eva.operations.mcp_plugins.skill_evaluation import _pure

    return isinstance(code, str) and len(code) <= 32_000 and _pure(code)


def _candidate_hashes(source):
    from eva.operations.mcp_plugins.skill_evaluation import _candidates

    if not isinstance(source, str) or len(source) > 64_000:
        return set()
    try:
        candidates = [s for s, _ in _candidates(source, "")]
        return {_sha(s) for s in candidates} if all(map(_pure_code, candidates)) else set()
    except (ValueError, RecursionError, TypeError):
        return set()


def _evaluate(name, args, result, cid, previous):
    from eva.operations.mcp_plugins.skill_evaluation import _matches, exact_checks

    action = args.get("action")
    inputs, cases = _inputs(args)
    target = previous.inputs if previous and previous.inputs else inputs
    missing = _Pending(SkillGap("evidence_missing", False), target)
    if previous and not previous.gap.retry_safe:
        return previous
    if (not cid or result is None or result.get("capability_id", cid) != cid
            or (name == _BUILD and args.get("service_id"))):
        return missing
    status = result.get("status")
    if (result.get("interrupted") is True or status in ("executor_unavailable", "interrupted")
            or (result.get("ok") is False and result.get("retry_safe") is False)):
        return _Pending(SkillGap("uncertain_effect", False), target)
    if result.get("ok") is False:
        if status == "checks_required":
            # The host rejected this attempt before running user code.
            return _Pending(SkillGap("checks_required", True), target)
        if status in ("verification_failed", "pending_checks") and (
                result.get("retry_safe") is True or (action == "create_or_update" and _pure_code(args.get("python_code")))):
            reason = "repair_required" if status == "pending_checks" or exact_checks(cases) else "checks_required"
            return _Pending(SkillGap(reason, True), target)
        if (status == "not_found" and action == "run") or (
                result.get("retry_safe") is True and status in ("execution_failed", "invalid_result")):
            return _Pending(SkillGap("repair_required", True), target)
        return _Pending(SkillGap("uncertain_effect", False), target)
    if result.get("ok") is not True or result.get("capability_id") != cid:
        return missing
    if name == _REPAIR:
        code = args.get("nieuwe_code_of_json")
        checks = _json(args.get("test_cases_of_pytest"))
        if (result.get("installed") is True and result.get("promoted") is True
                and not result.get("smoke_only") and _suite(result, checks)
                and isinstance(result.get("code_sha"), str) and result["code_sha"] in _candidate_hashes(code)):
            return _Pending(SkillGap("run_required", True), target, result["code_sha"])
        return previous or missing
    digest = result.get("code_sha256")
    if not isinstance(digest, str) or not _HEX.fullmatch(digest):
        return missing
    if action == "create_or_update":
        code = args.get("python_code")
        if (status not in ("created_and_verified", "reused_existing") or not _pure_code(code)
                or (status == "created_and_verified" and digest != _sha(code))
                or result.get("verified") is not True or not _suite(result, cases)):
            return missing
        if not inputs:
            return _Pending(SkillGap("run_required", True), target, digest)
        if _fingerprint(result.get("output")) != _fingerprint(result.get("test_output")):
            return missing
    elif action != "run" or cases is not None or (previous and previous.code != digest):
        return missing
    if not inputs or inputs != target or not _matches(result.get("output"), {}):
        return missing
    return None


def _pending(receipts):
    unresolved = {}
    seen = set()
    for receipt in receipts:
        request = _request(receipt.call)
        if request is None or receipt.call.call_id in seen:
            continue
        seen.add(receipt.call.call_id)
        name, args, connector, spec = request
        if name == _BUILD and args.get("action") in ("list", "inspect", "delete"):
            continue
        if name == _REPAIR and (args.get("actie") != _EVOLVE or args.get("pas_direct_toe") is not True):
            continue
        cid = _identity(args, name)
        key = connector, cid
        result = _trusted_result(receipt, connector, spec)
        previous = unresolved.get(key)
        required = previous.required_checks if previous else frozenset()
        pending = _evaluate(name, args, result, cid, previous)
        if name == _REPAIR or args.get("action") == "create_or_update":
            cases = _checks(name, args)
            if previous and result and result.get("ok") is True and not required <= cases:
                # A forged or older journal can bypass a pre-dispatch gate. A passing
                # score against a weaker oracle cannot close the earlier request.
                pending = _Pending(SkillGap("evidence_missing", False), previous.inputs)
            if pending and pending.gap.reason in ("repair_required", "run_required"):
                required |= cases
        if pending:
            unresolved[key] = replace(pending, required_checks=required)
        else:
            unresolved.pop(key, None)
    return unresolved


def skill_gap(receipts) -> SkillGap | None:
    pending = _pending(receipts)
    if not pending:
        return None
    # Never prompt for a retry when any external effect remains uncertain.
    return min((p.gap for p in pending.values()), key=lambda gap: gap.retry_safe)


def _duplicate_attempt(receipts, request):
    name, args, connector, _ = request
    field = "params_json" if name == _BUILD else "test_cases_of_pytest"
    source = "python_code" if name == _BUILD else "nieuwe_code_of_json"
    for receipt in receipts:
        prior = _request(receipt.call)
        if not prior or prior[0] != name or prior[2] != connector:
            continue
        old = prior[1]
        if (_identity(args, name) == _identity(old, name) and args.get(source) == old.get(source)
                and _fingerprint(_json(args.get(field))) == _fingerprint(_json(old.get(field)))):
            return True
    return False


def skill_followup_allowed(receipts, call, *, recovering=False) -> bool:
    """A bounded second decision can fix only the outstanding pure calculation."""
    pending = _pending(receipts)
    if not pending:
        return not recovering or call.name == "save_work_progress"
    if any(not entry.gap.retry_safe for entry in pending.values()):
        return False  # Never switch tools, identity or delegation to repeat an uncertain effect.
    request = _request(call)
    if request is None:
        return (not recovering or call.name in ("discover_tools", "discover_connector_tools", "save_work_progress")
                or (call.name == "manage_connected_services" and call.arguments == {"action": "status"}))
    name, args, connector, _ = request
    if name == _BUILD and args.get("action") in ("list", "inspect"):
        return True
    previous = pending.get((connector, _identity(args, name)))
    if not previous:
        return not recovering
    if ((name == _REPAIR or args.get("action") == "create_or_update")
            and not previous.required_checks <= _checks(name, args)):
        return False
    if name == _REPAIR:
        return (args.get("actie") == _EVOLVE and not _duplicate_attempt(receipts, request)
                and bool(_candidate_hashes(args.get("nieuwe_code_of_json"))))
    inputs, _ = _inputs(args)
    if args.get("service_id") or not inputs or (previous.inputs and inputs != previous.inputs):
        return False
    if args.get("action") == "run":
        return previous.gap.reason == "run_required"
    return (args.get("action") == "create_or_update" and _pure_code(args.get("python_code"))
            and not _duplicate_attempt(receipts, request))

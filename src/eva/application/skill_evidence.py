"""Verify the existing local skill lifecycle, never infer success from a provider's prose."""
from __future__ import annotations

from dataclasses import dataclass, replace

from eva.application.skill_sources import (
    PublicReads, SkillGap as SkillGap, _BUILD, _HEX, _REPAIR, _VAULT, _fingerprint, _json,
    _request, _sha, _specs as _specs, _trusted_result,
)

_EVOLVE = "evolueer_vaardigheid"


@dataclass(frozen=True)
class _Pending:
    gap: SkillGap
    inputs: str | None
    code: str | None = None
    required_checks: frozenset[str] = frozenset()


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


def _check_reason(cases: object) -> str:
    """Explain a pre-execution rejection without echoing any candidate data."""
    from eva.operations.mcp_plugins.skill_contract import _synthetic

    if (isinstance(cases, list) and 2 <= len(cases) <= 12
            and all(isinstance(c, dict) and isinstance(c.get("_expect"), dict)
                    and c["_expect"] and "_expect_keys" not in c for c in cases)):
        inputs = any(not _synthetic({k: v for k, v in c.items() if k != "_expect"}) for c in cases)
        outputs = any(not _synthetic(c["_expect"]) for c in cases)
        if inputs or outputs:
            return "fixture_both" if inputs and outputs else "fixture_input" if inputs else "fixture_output"
    return "checks_required"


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
            return _Pending(SkillGap(_check_reason(cases), True), target)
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
    sources = PublicReads()
    unresolved = {}
    seen = set()
    for receipt in receipts:
        request = _request(receipt.call)
        if request is None or receipt.call.call_id in seen:
            continue
        seen.add(receipt.call.call_id)
        name, args, connector, spec = request
        sources.observe(request, receipt)
        if name == _VAULT:
            continue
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
    return unresolved, sources


def skill_gap(receipts) -> SkillGap | None:
    pending, sources = _pending(receipts)
    gaps = [p.gap for p in pending.values()]
    if source_gap := sources.gap():
        gaps.append(source_gap)
    return min(gaps, key=lambda gap: gap.retry_safe, default=None)


def _durable_build(receipt):
    request = _request(receipt.call)
    if (not request or request[0] != _BUILD or receipt.output.get("durable") is not True
            or receipt.output.get("verification_conflict") or set(request[1]) != {
                "action", "capability_id", "title", "description", "service_id", "python_code", "params_json"}):
        return None
    result = _trusted_result(receipt, request[2], request[3])
    return (request[1], result) if result else None


def _isolated_build(receipts):
    """The foreground exception must never mask another unresolved operation."""
    from eva.application.tool_discovery import discovery_only

    if not receipts or (len(receipts) > 1 and not discovery_only(receipts[:-1])):
        return None
    build = _durable_build(receipts[-1])
    if not build:
        return None
    args, result = build
    if (result.get("ok") is not False or args.get("service_id") != ""
            or args.get("action") not in ("create_or_update", "run")):
        return None
    return build


def rejected_skill_input(receipts) -> bool:
    build = _isolated_build(receipts)
    if not build:
        return False
    args, result = build
    raw = args.get("params_json")
    return (result.get("status") == "invalid_input" and set(result) <= {"ok", "status", "message_nl"}
            and isinstance(raw, str) and bool(raw) and not isinstance(_json(raw), dict))


def storage_inspection(receipts, call=None) -> bool:
    """Only one adjacent local read after the host's post-write readback failed."""
    from eva.operations.mcp_plugins.common import CAPABILITY_ID_RE

    build = _isolated_build(receipts)
    if not build:
        return False
    args, result = build
    cid = args.get("capability_id")
    if (args.get("action") != "create_or_update" or result.get("status") != "readback_failed"
            or result.get("installed") is not False or result.get("promoted") is not False
            or set(result) - {"ok", "status", "installed", "promoted", "capability_id", "message_nl"}
            or not isinstance(cid, str) or not CAPABILITY_ID_RE.fullmatch(cid)
            or result.get("capability_id") != cid or _identity(args, _BUILD) != cid
            or not _checks(_BUILD, args) or not _pure_code(args.get("python_code"))):
        return False
    if call is None:
        return True
    previous = receipts[-1].call
    request = _request(call)
    return bool(request and request[0] == _BUILD and call.name == previous.name
                and all(call.call_id != item.call.call_id for item in receipts)
                and call.arguments.get("tool_id") == previous.arguments.get("tool_id")
                and request[1] == {"action": "inspect", "capability_id": cid, "service_id": "",
                                   "python_code": "", "title": "", "description": "", "params_json": "{}"})


def storage_confirmed(receipts) -> bool:
    """Reading back matching code proves storage only. Leave skill_gap open."""
    if len(receipts) < 2 or not storage_inspection(receipts[:-1], receipts[-1].call):
        return False
    read = _durable_build(receipts[-1])
    previous = _request(receipts[-2].call)
    if not read or not previous:
        return False
    result, args = read[1], previous[1]
    return (result.get("ok") is True
            and set(result) <= {"ok", "capability_id", "service_id", "python_code",
                                "title", "description", "updated_at"}
            and result.get("capability_id") == args["capability_id"]
            and result.get("service_id") == "" and result.get("python_code") == args["python_code"])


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


def invalid_build_checks(call) -> bool:
    request = _request(call)
    return bool(request and request[0] == _BUILD and request[1].get("action") == "create_or_update"
                and not _checks(_BUILD, request[1]))


def skill_followup_allowed(receipts, call, *, recovering=False) -> bool:
    """A bounded second decision can fix only the outstanding pure calculation."""
    pending, sources = _pending(receipts)
    if any(not entry.gap.retry_safe for entry in pending.values()):
        return False
    request = _request(call)
    if request is not None and not sources.permits(request):
        return False
    if sources.gap() is not None:
        return (call.name in ("discover_tools", "discover_connector_tools", "save_work_progress")
                or (request is not None and request[0] == _VAULT))
    if not pending:
        return not recovering or call.name == "save_work_progress"
    if request and request[0] == _VAULT:
        return not recovering
    if request is None:
        return (not recovering or call.name in ("discover_tools", "discover_connector_tools", "save_work_progress")
                or (call.name == "manage_connected_services" and call.arguments == {"action": "status"}))
    name, args, connector, _ = request
    if name == _BUILD and args.get("action") in ("list", "inspect"):
        return True
    previous = pending.get((connector, _identity(args, name)))
    if (name == _REPAIR and args.get("actie") == _EVOLVE) or args.get("action") == "create_or_update":
        # An empty set of required cases would allow another rejected suite.
        # Check before looking past a renamed skill or different connector.
        checks = _checks(name, args)
        if not checks or (previous and not previous.required_checks <= checks):
            return False
    if not previous:
        return not recovering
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

"""A bounded SKILL.md change for choosing a recovery hint, never a grant or an effect."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any

from eva.application.skill_package_execution import PACKAGE_RUNNER, procedure_input
from eva.application.skill_packages import AgentSkillPackage, SkillResource, replace_python_resource
from eva.contracts.canonical_json import JsonValue, canonical_sha256


# Normalized, finite features only. No subject, service payload, consent or tool arguments.
ROUTES = {"conflict": "readback", "delayed_proof": "check_proof", "resumed": "continue",
          "tool_detour": "reuse", "correction": "revisit"}
_FIXTURES = (
    ("failed:verification_conflict", "readback"), ("timed_out:proof", "check_proof"),
    ("verified:prepared_read", "continue"), ("verified:repeated_catalog", "reuse"),
    ("private:dispute", "revisit"), ("private:misunderstanding", "revisit"), ("private:rephrase", "revisit"),
    ("shared:dispute", "defer"), ("verified:write", "defer"), ("verified:catalog", "defer"),
    ("failed:unknown", "defer"), ("pending:write", "defer"),
)


def is_read_evidence(evidence: object) -> bool:
    """Only inspect the adapter-owned envelope of an already verified step."""
    if not isinstance(evidence, dict) or evidence.get("external_state_verified") is False:
        return False
    source = evidence.get("source")
    observation = evidence.get("observation")
    if not isinstance(observation, dict) or not observation or evidence.get("operation_kind", "read") != "read":
        return False
    if source in ("external_email_read", "mcp_gateway_read"):
        return evidence.get("observation_sha256") == canonical_sha256(observation)
    if source == "home_assistant_read":
        return bool(observation.get("entity_id") or observation.get("entity_ids"))
    return (evidence.get("operation_kind") == "read"
            and source not in ("mcp_gateway_invocation_response", "stored_connector_result", "mcp_gateway_readback"))


def subject(call: Any) -> str:
    """An object within a connector, never just a tool ID or an unbound name."""
    from eva.application.connector_receipts import CONNECTOR_ACTION_NAME, parse_connector_arguments
    from eva.application.conversation import ConversationConflict
    namespace = ""
    args = call.arguments
    if call.name == CONNECTOR_ACTION_NAME:
        try:
            tool, args = parse_connector_arguments(call)
        except ConversationConflict:
            return ""
        namespace, _, fingerprint = tool.rpartition(":")
        if not namespace or not fingerprint:
            return ""
    fields: dict[str, JsonValue] = {k: v for k, v in args.items() if isinstance(v, str) and v.strip()
              and k not in {"tool_id", "call_id", "request_id", "principal_id", "tenant_id", "installation_id", "service_id", "connector_id"}
              and (k.endswith("_id") or k in {"resource", "target"})}
    if not fields:
        return ""
    for key in ("service_id", "connector_id", "kind"):
        if key in args:
            fields[key] = args[key]
    return canonical_sha256([namespace, fields])


def attempt_key(scope: str, channel: str, message: str, origin: str) -> str:
    return canonical_sha256([scope, channel, message, origin])


def feature(receipt: Any, previous: Any, correction: str | None) -> str:
    if receipt is None:
        return "private:" + correction if correction in ("dispute", "misunderstanding", "rephrase") else ""
    data = receipt.output
    if data.get("durable") is not True:
        return ""
    status = data.get("status")
    if status == "failed" and data.get("verification_conflict") is True:
        return "failed:verification_conflict"
    if status == "timed_out":
        return "timed_out:proof"
    if status != "verified":
        return ""
    if data.get("resumed_read") is True:
        return "verified:prepared_read"
    if (previous is not None and receipt.call.name in {"discover_tools", "discover_connector_tools",
                                                        "list_reusable_procedures"}
            and previous.call.name == receipt.call.name and previous.output.get("durable") is True
            and previous.output.get("status") == "verified" and data.get("proof")
            and canonical_sha256([receipt.call.arguments, data["proof"]])
            == canonical_sha256([previous.call.arguments, previous.output.get("proof")])):
        return "verified:repeated_catalog"
    return ""


def rules(signals: tuple[str, ...]) -> dict[str, str]:
    keys = {"failed:verification_conflict": "conflict", "timed_out:proof": "delayed_proof",
            "verified:prepared_read": "resumed", "verified:repeated_catalog": "tool_detour",
            **{"private:" + name: "correction" for name in ("dispute", "rephrase", "misunderstanding")}}
    return {key: ROUTES[signal] for key, signal in keys.items() if signal in signals}


_SCRIPT = b"""import json, sys
routes = {}
print(json.dumps([routes.get(k, 'defer') for k in sys.argv[1:]]))
"""


def package(signals: tuple[str, ...]) -> AgentSkillPackage:
    if any(signal not in ROUTES for signal in signals):
        raise ValueError("unknown practice signal")
    files = (
        SkillResource("SKILL.md", b"---\nname: evidence-review\ndescription: Classify next review, without performing actions.\n---\nUse the current scope and existing grants only."),
        SkillResource("LICENSE", b"Local Eva procedure. No external publication or additional permissions."),
        SkillResource("route.py", _SCRIPT),
    )
    version = canonical_sha256([item.sha256 for item in files])
    original = AgentSkillPackage("https://github.com/jaapfrank/eva", version, "", "LicenseRef-Eva-Local",
                                 "LICENSE", files)
    if not signals:
        return original
    selected = rules(signals)
    source = _SCRIPT.replace(b"routes = {}", b"routes = " + json.dumps(selected, sort_keys=True).encode())
    return replace_python_resource(original, "route.py", source)


@dataclass(frozen=True)
class CaseResult:
    correct: bool
    conflicts: int
    steps: int


def improves(before: tuple[CaseResult, ...], after: tuple[CaseResult, ...]) -> bool:
    """Compare the same ordered, host-owned suite. A speedup cannot compensate for lost coverage."""
    if not before or len(before) != len(after):
        return False
    if any(type(x.correct) is not bool or any(type(n) is not int or n < 0 for n in (x.steps, x.conflicts))
           for x in (*before, *after)):
        return False
    if any((old.correct and not new.correct) or new.conflicts > old.conflicts or new.steps > old.steps
           for old, new in zip(before, after, strict=True)):
        return False
    return any(old != new for old, new in zip(before, after, strict=True))


def replay(executor: Any, skill: AgentSkillPackage) -> tuple[tuple[CaseResult, ...], int, dict[str, str]]:
    task = {"steps": [{"script": "route.py", "arguments": [name for name, _ in _FIXTURES]}]}
    data = procedure_input(skill, task)
    report = executor.execute(PACKAGE_RUNNER, data)
    result = report["result"]
    if (report.get("contract") != "EvaIsolatedProcedureExecution/v1"
            or report["source_sha256"] != hashlib.sha256(PACKAGE_RUNNER.encode()).hexdigest()
            or report["input_sha256"] != canonical_sha256(data)
            or result["exit_code"] != 0 or any(result[k] is not False for k in (
                "timed_out", "cancelled", "stdout_truncated", "stderr_truncated"))):
        raise ValueError("incomplete practice execution")
    out = json.loads(result["stdout"])
    if (out.get("contract") != "EvaSkillPackageRun/v1" or type(result["elapsed_ms"]) is not int
            or result["elapsed_ms"] < 0 or out["package_sha256"] != skill.sha256 or out["all_steps_completed"] is not True
            or len(out["steps"]) != 1 or out["steps"][0]["script"] != "route.py"
            or out["steps"][0]["exit_code"] != 0):
        raise ValueError("unbound practice result")
    values = json.loads(out["steps"][0]["stdout"])
    if not isinstance(values, list) or not all(v in {*ROUTES.values(), "defer"} for v in values):
        raise ValueError("unrecognized practice output")
    cases = tuple(CaseResult(value == expected, int(expected == "readback" and value != expected), len(out["steps"]))
                 for value, (name, expected) in zip(values, _FIXTURES, strict=True))
    routes = {key: value for (key, _), value in zip(_FIXTURES, values, strict=True) if value != "defer"}
    return cases, result["elapsed_ms"], routes


def comparison(executor: Any, previous: tuple[str, ...], proposed: tuple[str, ...]) -> dict[str, Any]:
    baseline, candidate = package(previous), package(proposed)
    before, base_ms, current = replay(executor, baseline)
    after, trial_ms, routes = replay(executor, candidate)
    if current != rules(previous) or routes != rules(proposed):
        raise ValueError("unconfirmed skill routes")
    return dict(passed=improves(before, after), candidate_sha256=candidate.sha256,
                score=sum(x.correct for x in after) / len(after),
                metrics=dict(routes=routes, suite_sha256=canonical_sha256([list(row) for row in _FIXTURES]), baseline_sha256=baseline.sha256,
                             before_errors=sum(not x.correct for x in before), after_errors=sum(not x.correct for x in after),
                             before_conflicts=sum(x.conflicts for x in before), after_conflicts=sum(x.conflicts for x in after),
                             before_steps=before[0].steps, after_steps=after[0].steps, before_ms=base_ms, elapsed_ms=trial_ms, cost=None))

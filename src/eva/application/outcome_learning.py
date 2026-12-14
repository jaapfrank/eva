"""Induce bounded decision rules from typed results. Never execute learned text."""
from __future__ import annotations

from dataclasses import dataclass

# Shared, fixed patterns for PostgreSQL and the current private turn. These
# denote a request to revisit context, never consent, facts or a proven error.
REVISIT = {
    "rephrase": r"^(nee[, .!]+)?ik (zei|bedoel|bedoelde|vroeg)( |,|[.?!]|$)",
    "dispute": r"^(nee[, .!]+)?(dat |dit |het )?(klopt niet|is onjuist|is fout|is niet waar|werkt niet)( |,|[.?!]|$)",
    "misunderstanding": r"^(nee[, .!]+)?(je (begrijpt|snapt|hoort) me niet|verkeerd begrepen)( |,|[.?!]|$)",
}
FAILURE_FIELDS = ("ok", "success", "isError", "status", "returncode", *REVISIT)


def revisit(turn, recent):
    import re
    from datetime import datetime
    if not recent or recent[-1].role != "assistant":
        return None
    age = datetime.fromisoformat(turn.occurred_at) - datetime.fromisoformat(recent[-1].occurred_at)
    if not 0 <= age.total_seconds() <= 900:
        return None
    return next((k for k, expr in REVISIT.items() if re.search(expr, turn.text.strip(), re.I)), None)


BAD_STATUS = frozenset({"failed", "error", "failure", "unavailable", "verification_failed",
                        "needs_credentials", "invalid_result", "execution_failed", "blocked"})
CATALOG = frozenset({"discover_tools", "discover_connector_tools", "manage_connected_services",
                     "discover_network_and_vault", "list_reusable_procedures"})


def negative_fields(result):
    if not isinstance(result, dict):
        return ()
    bad = [name for name in ("ok", "success") if result.get(name) is False]
    if result.get("isError") is True:
        bad.append("isError")
    if type(result.get("returncode")) is int and result["returncode"] != 0:
        bad.append("returncode")
    if isinstance(result.get("status"), str) and result["status"].casefold() in BAD_STATUS:
        bad.append("status")
    return tuple(bad)


def receipt_failures(receipt):
    if receipt is None or receipt.output.get("status") != "verified":
        return ()
    data = receipt.output
    for name in ("result", "operation_result"):
        failure = negative_fields(data.get(name))
        if failure:
            return failure
    proof = data.get("proof")
    evidence = proof.get("evidence") if isinstance(proof, dict) else None
    if isinstance(evidence, dict):
        return negative_fields(evidence.get("observation"))
    return ()


def only_discovery(receipt):
    args = receipt.call.arguments
    return (receipt.call.name in CATALOG or
            (receipt.call.name == "use_vault_service" and args.get("operation") == "list_public") or
            (receipt.call.name == "build_and_run_capability" and args.get("action") in ("list", "inspect")))


@dataclass(frozen=True)
class Case:
    # Feature values are a field name or two small counters, never provider text.
    kind: str
    negative: bool
    fields: tuple[str, ...] = ()
    calls: int = 0
    limit: int = 0


def service_case(data):
    """Only unambiguous service assertions provide labels. Ignore arbitrary JSON data."""
    if not isinstance(data, dict):
        return None
    fields = negative_fields(data)
    if not fields and not (data.get("ok") is True or data.get("success") is True
                           or data.get("isError") is False or (type(data.get("returncode")) is int and data["returncode"] == 0)):
        return None
    return Case("service", bool(fields), fields)


def predict(case, policy):
    if case.kind == "work":
        return any(case.limit == limit and case.calls >= threshold for limit, threshold in policy["pressure"])
    return any(key in policy["fields"] for key in case.fields)


def empty():
    return {"fields": [], "pressure": []}


def valid(policy):
    if not isinstance(policy, dict) or set(policy) != {"fields", "pressure"}:
        return False
    fields, pressure = policy["fields"], policy["pressure"]
    return (isinstance(fields, list) and len(fields) <= len(FAILURE_FIELDS)
            and all(key in FAILURE_FIELDS for key in fields)
            and isinstance(pressure, list) and len(pressure) <= 16
            and all(isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)
                    and 4 <= pair[1] < pair[0] <= 4096 for pair in pressure))


def evolve(cases, reference) -> tuple[dict, int, int]:
    """Compare on identical evidence. Require repeated examples and no new mistakes."""
    if not valid(reference):
        raise ValueError("invalid reference")
    # Retain coverage on the entire current window, including successful work.
    def correct(candidate):
        return {i for i, case in enumerate(cases) if predict(case, candidate) == case.negative}

    # Drop support when the underlying private evidence expires or is erased.
    # A previous pressure rule must still spare all known successes.
    def supported(rule):
        limit, threshold = rule
        rows = [c for c in cases if c.kind == "work" and c.limit == limit]
        return (sum(not c.negative for c in rows) >= 2
                and all(c.negative or c.calls < threshold for c in rows)
                and sum(c.negative and c.calls >= threshold for c in rows) >= 2)

    reference = {"fields": [k for k in reference["fields"]
                            if sum(k in c.fields and c.negative for c in cases) >= 2],
                 "pressure": [rule for rule in reference["pressure"] if supported(rule)]}
    initial = correct(reference)
    best, covered = reference, initial
    for key in FAILURE_FIELDS:
        if key in best["fields"] or sum(key in c.fields and c.negative for c in cases) < 2:
            continue
        candidate = {**best, "fields": sorted([*best["fields"], key])}
        passed = correct(candidate)
        if passed > covered:
            best, covered = candidate, passed

    # Find the earliest warning that did not interrupt a measured successful job.
    # This never extends the grant or cuts off a task.
    for ceiling in sorted({c.limit for c in cases if c.kind == "work"}):
        rows = [c for c in cases if c.kind == "work" and c.limit == ceiling]
        successes = [c.calls for c in rows if not c.negative]
        if len(successes) < 2:
            continue
        threshold = max(4, max(successes) + 1)
        if sum(c.negative and c.calls >= threshold for c in rows) < 2:
            continue
        rules = [r for r in best["pressure"] if r[0] != ceiling]
        candidate = {**best, "pressure": [*rules, [ceiling, threshold]]}
        if valid(candidate) and (passed := correct(candidate)) > covered:
            best, covered = candidate, passed
    return best, len(initial), len(covered)

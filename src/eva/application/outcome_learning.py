"""Induce bounded decision rules from typed results. Never execute learned text."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re

from eva.application.direct_contact import _SPEAKER, after_unbound_turn
from eva.application.guest_conversation import guest_turn
from eva.contracts.canonical_json import canonical_sha256

# Shared, fixed patterns for PostgreSQL and the current private turn. These
# denote a request to revisit context, never consent, facts or a proven error.
# Match only at the start of the utterance. The optional display label
# carries no authority and cannot select a speaker or a previous turn.
_START = rf"^(?:{_SPEAKER.pattern})?(?:nee[, .!]+)?"
_END = r"(?:[ ,.!?]|$)"
REVISIT = {
    "rephrase": _START + r"ik (zei|bedoel|bedoelde|vroeg)" + _END,
    "dispute": (_START + r"(?:(?:dat |dit |het )?(?:klopt (?:echt )?niet|is onjuist|is fout|"
                r"is (?:helemaal )?niet (?:waar|zo)|werkt niet)|"
                r"(?:er (?:is|was|ligt|lag|staat|stond|zit|loopt|zijn|waren|liggen|staan)|"
                r"[, ]*(?:en )?(?:daarbij|bovendien|toch|daar|hier) (?:was|is|lag|ligt|stond|staat) er) "
                r"(?:(?:hier|daar|nu|toch|echt|helemaal) ){0,3}(?:geen|niemand|niets|niks))" + _END),
    "misunderstanding": (_START + r"(?:(?:je|jij) (?:begrijpt|snapt|hoort|verstaat) (?:me|mij|het) "
                          r"(?:(?:weer|nog steeds|helemaal) )?(?:niet|verkeerd)|"
                          r"(?:(?:je hebt|jij hebt) (?:me|mij|het|dat) (?:weer )?)?"
                          r"(?:(?:verkeerd|niet goed) (?:begrepen|gehoord|verstaan)|misverstaan)|"
                          r"dat (?:zei|bedoelde) ik niet)" + _END),
    "adjustment": (_START + r"((dat|dit|het) is (me|mij) (toch )?te [a-z]+|"
                   r"((nu|vandaag|vanavond|deze keer|dit keer) (toch )?liever |"
                   r"(dat|dit|het) mag (wel )?)(wat|iets|een beetje) ([a-z]+er|anders))( |,|[.?!]|$)"),
}
FAILURE_FIELDS = ("ok", "success", "isError", "status", "returncode", *REVISIT)


# Cross-channel excerpts, reminders and family context are interleaved by the
# host. None can supply either side of the current private journal exchange.
_INTERLEAVED = frozenset({"Gezinscontext", "Eerder privégesprek", "Eva via privé-Telegram",
                          "Eva via persoonlijke herinnering"})


def previous_exchange(turn, recent):
    """Use only the last intact pair from the current, already scoped journal.

    The journal checks tenant, person, channel and erasure. API-supplied context
    has no journal digest. Never look past a newer question or an unbound reply.
    """
    if (not recent or guest_turn(turn) or after_unbound_turn(turn.text) or turn.audience.kind != "private_person"
            or turn.audience.principal_id != turn.principal_id
            or turn.project_id is not None or turn.observation_binding is not None
            or turn.reply_context is not None or turn.reply_context_sha256 is not None
            or turn.media_context is not None or turn.media_context_sha256 is not None
            or turn.conversation_id.startswith(("household:", "telegram:-", "initiative-task:"))
            or (turn.principal_id.startswith("telegram:") and turn.principal_id != turn.conversation_id)):
        return None
    answer = recent[-1]
    if (answer.role != "Eva" or not answer.source_turn_sha256
            or answer.playback_status not in (None, "completed")):
        return None
    question = next((item for item in reversed(recent[:-1])
                     if item.role not in _INTERLEAVED or item.source_turn_sha256 is not None), None)
    if (question is None or question.role != "Gebruiker" or question.playback_status is not None
            or question.source_turn_sha256 != answer.source_turn_sha256
            or question.occurred_at > answer.occurred_at
            or answer.source_turn_sha256 == canonical_sha256({
                "conversation_id": turn.conversation_id, "message_id": turn.message_id})):
        return None
    age = datetime.fromisoformat(turn.occurred_at) - datetime.fromisoformat(answer.occurred_at)
    return (question, answer) if 0 <= age.total_seconds() <= 900 else None


def clarification_signal(text: str) -> str | None:
    """A phrasing cue alone. Linking a correction also requires an intact exchange."""
    return next((key for key, pattern in REVISIT.items()
                 if re.search(pattern, text.strip(" "), re.I)), None)


def revisit(turn, recent):
    signal = clarification_signal(turn.text)
    return signal if signal and previous_exchange(turn, recent) else None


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
    # Local replay ordinal only. Keep all receipts of one request on the same side.
    group: int | None = None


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


def _requests(rows):
    # Several service calls or resumed attempts can belong to a single request.
    return len({c.group if c.group is not None else -1 - i for i, c in enumerate(rows)})


def _supported(cases, reference):
    if not valid(reference):
        raise ValueError("invalid reference")
    # Drop support when the underlying private evidence expires or is erased.
    # A previous pressure rule must still spare all known successes.
    def supported(rule):
        limit, threshold = rule
        rows = [c for c in cases if c.kind == "work" and c.limit == limit]
        return (_requests(c for c in rows if not c.negative) >= 2
                and all(c.negative or c.calls < threshold for c in rows)
                and _requests(c for c in rows if c.negative and c.calls >= threshold) >= 2)

    return {"fields": [k for k in reference["fields"]
                       if _requests(c for c in cases if k in c.fields and c.negative) >= 2],
            "pressure": [rule for rule in reference["pressure"] if supported(rule)]}


def _correct(cases, policy):
    return {i for i, case in enumerate(cases) if predict(case, policy) == case.negative}


def evolve(cases, reference) -> tuple[dict, int, int]:
    """Compare on identical evidence. Require repeated examples and no new mistakes."""
    reference = _supported(cases, reference)
    initial = _correct(cases, reference)
    best, covered = reference, initial
    for key in FAILURE_FIELDS:
        if key in best["fields"] or _requests(c for c in cases if key in c.fields and c.negative) < 2:
            continue
        candidate = {**best, "fields": sorted([*best["fields"], key])}
        passed = _correct(cases, candidate)
        if passed > covered:
            best, covered = candidate, passed

    # Find the earliest warning that did not interrupt a measured successful job.
    # This never extends the grant or cuts off a task.
    for ceiling in sorted({c.limit for c in cases if c.kind == "work"}):
        rows = [c for c in cases if c.kind == "work" and c.limit == ceiling]
        successes = [c for c in rows if not c.negative]
        if _requests(successes) < 2:
            continue
        threshold = max(4, max(c.calls for c in successes) + 1)
        if _requests(c for c in rows if c.negative and c.calls >= threshold) < 2:
            continue
        rules = [r for r in best["pressure"] if r[0] != ceiling]
        candidate = {**best, "pressure": [*rules, [ceiling, threshold]]}
        if valid(candidate) and (passed := _correct(cases, candidate)) > covered:
            best, covered = candidate, passed
    return best, len(initial), len(covered)


def _partition(cases):
    """Reserve the newest quarter (at least two requests) per independent rule family."""
    buckets = {}
    for i, case in enumerate(cases):
        key = (case.kind, case.limit)
        group = case.group if case.group is not None else -1 - i
        buckets.setdefault(key, {}).setdefault(group, []).append(case)
    training, holdout = [], []
    for groups in buckets.values():
        count = max(2, (len(groups) + 3) // 4)
        for i, rows in enumerate(groups.values()):
            (holdout if i < count else training).extend(rows)
    return training, holdout


def validated_evolution(cases, reference):
    """Learn only on older requests. Test each addition separately on unseen requests.

    Discarding expired evidence always takes precedence over retaining a reference.
    Report the selected version or, if nothing passed, the rejected proposal.
    """
    retained = _supported(cases, reference)
    training, holdout = _partition(cases)
    proposal, _, _ = evolve(training, retained)
    selected = candidate = retained

    def add(policy, rule):
        if isinstance(rule, str):
            return {**policy, "fields": sorted([*policy["fields"], rule])}
        others = [r for r in policy["pressure"] if r[0] != rule[0]]
        return {**policy, "pressure": [*others, rule]}

    for kind in ("fields", "pressure"):
        for rule in proposal[kind]:
            if rule in retained[kind]:
                continue
            candidate = add(candidate, rule)
            trial = add(selected, rule)
            if not valid(trial):
                continue
            before, after = _correct(holdout, selected), _correct(holdout, trial)
            if (after > before and _requests(holdout[i] for i in after - before) >= 2
                    and _correct(training, trial) > _correct(training, selected)):
                selected = trial

    assessed = selected if selected != retained else candidate
    return (selected, len(_correct(cases, retained)), len(_correct(cases, selected)),
            len(holdout), len(_correct(holdout, retained)), len(_correct(holdout, assessed)))

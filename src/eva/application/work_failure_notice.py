"""Present terminal work failure honestly without manufacturing a successful result."""
from dataclasses import dataclass
from hashlib import sha256
import re


# Existing receipts bind the previous wording. Only new pre-call failures
# carry this marker, set by the queue while it still owns an admitted row.
PRE_CALL_DEADLINE = sha256(b"deadline_expired:before_call:v1").hexdigest()
FAILURE_STATES = frozenset({"failed", "needs_help", "ambiguous"})
DELIVERY_STATES = frozenset({"succeeded", "verified"}) | FAILURE_STATES
_INTERNAL_WORK_ID_RE = re.compile(r"\bwork:[A-Za-z0-9:_-]+\b")


def _compact_failure_excerpt(report: str, *, max_len: int) -> str:
    """Return a concise, human-safe excerpt of a long failure report without internal work IDs."""
    cleaned = _INTERNAL_WORK_ID_RE.sub("", report)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or max_len < 24:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    window = cleaned[: max_len - 1].rstrip()
    for sep in (". ", "! ", "? "):
        idx = window.rfind(sep)
        if idx >= max_len // 2:
            return window[: idx + 1].rstrip()
    if " " in window:
        window = window.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{window}…" if window else ""


@dataclass(frozen=True)
class WorkFailureNotice:
    work_id: str
    spec_sha256: str
    state: str
    completed_at: str
    output: str

    @property
    def output_sha256(self):
        return sha256(self.output.encode()).hexdigest()

    def to_payload(self):
        return {"contract": "EvaWorkFailureNotice/v1", "work_id": self.work_id,
                "spec_sha256": self.spec_sha256, "state": self.state,
                "completed_at": self.completed_at, "output": self.output,
                "output_sha256": self.output_sha256}


def step_limit_notice(count: int) -> str:
    previous = ("Ik heb één eerdere terugmelding uit die reeks bewaard. " if count == 1
                else f"Ik heb {count} eerdere terugmeldingen uit die reeks bewaard. " if count else "")
    return ("Door de staplimiet is de volgende stap niet gestart. " + previous +
            "De opdracht is nog niet af.")


BLOCKED_BEFORE_DISPATCH = ("Mijn lokale controle liep vast bij het verwerken van het antwoord. "
            "Vanuit die controle is geen externe actie gestart. "
            "Eerdere handelingen staan daar los van.")


def checked_explanation(work) -> str | None:
    """Refine the private status only when the journal confirms no dispatch."""
    reason = _notice_explanation(work)
    if (reason == BLOCKED_BEFORE_DISPATCH and getattr(work, "error_fingerprint", None) == sha256(
            b"ConversationConflict:program requested an unadmitted subcall").hexdigest()):
        return ("Ik probeerde een hulpmiddel via de verkeerde route te gebruiken. "
                "Die stap is niet gestart. De opdracht is nog niet af.")
    return reason


def _notice_explanation(work) -> str | None:
    """Only share the bounded journal explanation for the matching failure state."""
    if (work.state == "needs_help" and getattr(work, "error_code", None) == "deadline_expired"
            and getattr(work, "error_fingerprint", None) == PRE_CALL_DEADLINE
            and getattr(work, "call_id", True) is None):
        return "De tijdslimiet was al verstreken. Ik ben deze poging niet gestart."
    if (work.state == "failed" and getattr(work, "error_code", None) == "budget_exceeded"
            and getattr(work, "error_fingerprint", None) == sha256(
                b"_StepNotStarted:step limit before dispatch").hexdigest()):
        # Only the host's fixed, retained message may accompany a follow-up.
        # Never copy a model's partial report into private continuity.
        report = getattr(work, "failure_report", None)
        if isinstance(report, str) and any(report == step_limit_notice(n) for n in range(33)):
            return report
    value = getattr(work, "execution_check", None)
    if (work.state == "ambiguous" and getattr(work, "error_code", None) == "internal_error"
            and isinstance(value, str) and 0 < len(value) <= 200 and value.strip()):
        return value
    return None


def delivery_outcome(work, *, include_execution_check: bool = True):
    """Callers retain all existing audience, retention and destination checks."""
    if work.stop_requested_at is not None:
        return None
    if work.state in {"succeeded", "verified"}:
        return work.result
    if work.state not in FAILURE_STATES:
        return None
    report = getattr(work, "failure_report", None)
    error_code = getattr(work, "error_code", None)
    # Keep the full failure report in the work record and explicit status/result
    # route. Automatic chat return must not spill that diagnostic report.
    context = work.title[:160].strip()
    repair_notice = getattr(work, "repair_notice", None)
    if work.state == "ambiguous":
        context = _INTERNAL_WORK_ID_RE.sub("", context).strip()
        # Prior delivery acknowledgements bind these exact bytes.
        explanation = _notice_explanation(work) if include_execution_check else None
        text = explanation or {
            "timed_out": "De tijdslimiet verstreek voordat ik het resultaat kon controleren.",
            "cancelled": "De uitvoering werd onderbroken voordat ik het resultaat kon controleren.",
            "provider_unavailable": "De verbinding viel weg voordat ik het resultaat kon controleren.",
            "provider_transient": "Ik ontving geen definitieve terugmelding van de dienst.",
        }.get(error_code or "", "De uitvoering is afgebroken zonder bevestigd eindresultaat.")
        if not explanation:
            text += " Een mogelijke wijziging moet ik eerst teruglezen, zodat ik die niet nog eens uitvoer."
    elif isinstance(repair_notice, str) and repair_notice:
        text = repair_notice
    elif (work.state == "failed" and error_code in {"budget_exceeded", "incomplete_work"}
          and isinstance(report, str) and report.strip()
          and not report.startswith("input_budget_exceeded:")):
        # Put the concrete obstacle first and keep internal identifiers out of
        # short messages as well. Never present an unfinished task as a result.
        context = _INTERNAL_WORK_ID_RE.sub("", context).strip()
        prefix = ("De limiet voor deze poging is bereikt. " if error_code == "budget_exceeded"
                  else "Nog open. ")
        context_overhead = len("Over " + context + ": ") if context else 0
        excerpt = _compact_failure_excerpt(report.strip(), max_len=390 - context_overhead - len(prefix))
        text = prefix + (excerpt or "Er ontbreekt een controleerbaar resultaat.")
    elif error_code == "provider_transient":
        text = ("De modeldienst kon de volgende stap tijdelijk niet aannemen. "
                "De eerdere stappen zijn bewaard; de opdracht is nog niet af.")
    elif error_code == "provider_unavailable":
        text = "De dienst die ik nodig had was niet bereikbaar."
    elif work.state == "needs_help" and (reason := _notice_explanation(work)):
        context = _INTERNAL_WORK_ID_RE.sub("", context).strip()
        text = reason
    elif error_code in {"timed_out", "deadline_expired"}:
        text = ("Het duurde te lang en de uitvoering is gestopt. "
                "Een begonnen handeling kan al uitgevoerd zijn.")
    elif error_code == "budget_exceeded":
        text = "Ik kreeg deze opdracht niet af binnen mijn limiet voor deze poging."
    else:
        text = "Ik liep vast bij het uitvoeren en heb dit niet afgemaakt."
    if context and (not repair_notice or work.state == "ambiguous"):
        text = "Over " + context + ": " + text
    return WorkFailureNotice(work.spec.work_id, work.spec.sha256, work.state,
                             work.updated_at.isoformat(), text)

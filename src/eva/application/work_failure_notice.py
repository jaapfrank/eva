"""Present terminal work failure honestly without manufacturing a successful result."""
from dataclasses import dataclass
from hashlib import sha256
import re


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


def delivery_outcome(work):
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
        text = ("Ik weet niet of de laatste handeling is gelukt. "
                "Ik voer die niet nog eens uit zolang dat onduidelijk is.")
    elif isinstance(repair_notice, str) and repair_notice:
        text = repair_notice
    elif (work.state == "failed" and error_code in {"budget_exceeded", "incomplete_work"}
          and isinstance(report, str) and report.strip()
          and not report.startswith("input_budget_exceeded:")):
        cleaned_report = report.strip()
        if len(cleaned_report) <= 600:
            text = "Het lukte me niet om dit af te maken. " + cleaned_report
        else:
            prefix = "Het is nog niet af: "
            context_overhead = len("Over " + context + ": ") if (context and not repair_notice) else 0
            excerpt = _compact_failure_excerpt(
                cleaned_report,
                max_len=390 - context_overhead - len(prefix),
            )
            if excerpt:
                text = prefix + excerpt
            elif error_code == "budget_exceeded":
                text = "Ik kreeg deze opdracht niet af binnen mijn limiet voor deze poging."
            else:
                text = "Ik liep vast bij het uitvoeren en heb dit niet afgemaakt."
    elif error_code == "provider_transient":
        text = ("De modeldienst kon de volgende stap tijdelijk niet aannemen. "
                "De eerdere stappen zijn bewaard; de opdracht is nog niet af.")
    elif error_code == "provider_unavailable":
        text = "De dienst die ik nodig had was niet bereikbaar."
    elif error_code == "timed_out":
        text = ("Het duurde te lang en de uitvoering is gestopt. "
                "Een begonnen handeling kan al uitgevoerd zijn.")
    elif error_code == "budget_exceeded":
        text = "Ik kreeg deze opdracht niet af binnen mijn limiet voor deze poging."
    else:
        text = "Ik liep vast bij het uitvoeren en heb dit niet afgemaakt."
    if context and not repair_notice:
        text = "Over " + context + ": " + text
    return WorkFailureNotice(work.spec.work_id, work.spec.sha256, work.state,
                             work.updated_at.isoformat(), text)

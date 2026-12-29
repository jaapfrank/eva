"""Present terminal work failure honestly without manufacturing a successful result."""
from dataclasses import dataclass
from hashlib import sha256
import re

from eva.application.task_runtime import engine


# Existing receipts bind the previous wording. Only new pre-call failures
# carry this marker, set by the queue while it still owns an admitted row.
PRE_CALL_DEADLINE = sha256(b"deadline_expired:before_call:v1").hexdigest()
FAILURE_STATES = frozenset({"failed", "needs_help", "ambiguous"})
DELIVERY_STATES = frozenset({"succeeded", "verified"}) | FAILURE_STATES
_INTERNAL_WORK_ID_RE = re.compile(r"\bwork:[A-Za-z0-9:_-]+\b")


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


BLOCKED_BEFORE_DISPATCH = ("Mijn lokale controle liep vast bij het verwerken van het antwoord. "
            "Vanuit die controle is geen externe actie gestart. "
            "Eerdere handelingen staan daar los van.")


_STEP_LIMIT = sha256(b"_StepNotStarted:step limit before dispatch").hexdigest()
_UNADMITTED = sha256(b"ConversationConflict:program requested an unadmitted subcall").hexdigest()


def step_limit_notice(count: int) -> str:
    return engine().step_limit_notice(count)


def checked_explanation(work) -> str | None:
    return engine().checked_explanation(work)


def delivery_outcome(work, *, include_execution_check: bool = True):
    """Callers retain all existing audience, retention and destination checks."""
    return engine().delivery_outcome(work, include_execution_check)

"""Pin the pre-migration journal bytes across all failure paths."""
from datetime import datetime, UTC
from hashlib import sha256
from types import SimpleNamespace

from eva.application.work_failure_notice import (
    BLOCKED_BEFORE_DISPATCH, PRE_CALL_DEADLINE, checked_explanation, delivery_outcome, step_limit_notice,
)


def test_native_delivery_keeps_original_terminal_payloads():
    work = SimpleNamespace(spec=SimpleNamespace(work_id="work:private", sha256="d"*64),
        stop_requested_at=None, updated_at=datetime(2026, 12, 17, tzinfo=UTC),
        title="Taak work:private 📝", result=object(), call_id=None, execution_check=BLOCKED_BEFORE_DISPATCH)
    for work.state in ("verified", "succeeded", "running", "queued"):
        assert delivery_outcome(work) is (work.result if work.state in {"verified", "succeeded"} else None)
    digests = []
    for work.state in ("failed", "needs_help", "ambiguous"):
        for work.error_code in ("internal_error", "timed_out", "cancelled", "deadline_expired",
                                "provider_unavailable", "provider_transient", "budget_exceeded", "incomplete_work"):
            for work.failure_report in ("", "input_budget_exceeded:x", "work:private " + "λ🙂\x1e漢字. " * 90):
                for include in (True, False):
                    notice = delivery_outcome(work, include_execution_check=include)
                    assert len(notice.output) <= 390
                    digests.append(notice.output_sha256)
    assert sha256("".join(digests).encode()).hexdigest() == "d8fb00f703259472e7fb821df7fd56f76ff252e093e8fa903f44d42077007e92"


def test_explanation_requires_exact_fingerprint_and_journal():
    work = SimpleNamespace(state="needs_help", error_code="deadline_expired", error_fingerprint=PRE_CALL_DEADLINE)
    assert checked_explanation(work) is None
    work.call_id = None
    explanation = checked_explanation(work)
    assert explanation is not None and "niet gestart" in explanation
    work.state, work.error_code = "failed", "budget_exceeded"
    work.error_fingerprint = sha256(b"_StepNotStarted:step limit before dispatch").hexdigest()
    for n in (0, 1, 2, 32, 33):
        work.failure_report = step_limit_notice(n)
        assert checked_explanation(work) == (work.failure_report if n <= 32 else None)

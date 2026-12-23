"""Failure reports remain failure notices, with no fabricated success output."""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from eva.application.work_failure_notice import delivery_outcome, WorkFailureNotice
from eva.application.work_result_presentation import work_failure_description


@pytest.mark.parametrize("check", [None, False, object(), " ", "s" * 201, "Mijn hulpmiddel stopte vóór verzending."])
def test_checked_explanation_is_specific_and_bounded(check):
    work = SimpleNamespace(state="ambiguous", error_code="internal_error", title="Taak work:private",
        execution_check=check, stop_requested_at=None, updated_at=datetime(2026, 12, 17, tzinfo=UTC),
        spec=SimpleNamespace(work_id="work:private", sha256="d"*64))
    notice = delivery_outcome(work)
    assert isinstance(notice, WorkFailureNotice)
    assert "work:" not in notice.output
    if isinstance(check, str) and check.startswith("Mijn"):
        assert notice.output.endswith(check)
        work.error_code = "timed_out"
        timed_out = delivery_outcome(work)
        assert isinstance(timed_out, WorkFailureNotice) and check not in timed_out.output
    else:
        assert "teruglezen" in notice.output


def test_budget_description_retains_complete_report_without_marking_success():
    report = "Saved configuration.\nThe result still needs review."
    text = work_failure_description("budget_exceeded", report)
    assert text.endswith(report)
    assert "niet als afgerond resultaat bevestigd" in text
    assert "budget" in text
    assert report not in work_failure_description("internal_error", report)


@pytest.mark.parametrize("error_code", ["budget_exceeded", "incomplete_work"])
def test_failure_delivery_reuses_report_and_respects_stop(error_code):
    work = SimpleNamespace(state="failed", error_code=error_code, failure_report="Saved draft.",
        title="Example", stop_requested_at=None, result=None, updated_at=datetime(2026,9,24,tzinfo=UTC),
        spec=SimpleNamespace(work_id="work:one", sha256="a"*64))
    notice = delivery_outcome(work)
    assert isinstance(notice, WorkFailureNotice) and notice.state == "failed"
    assert notice.output.endswith("Saved draft.")
    assert "Het lukte me niet" not in notice.output
    assert ("Nog open." if error_code == "incomplete_work" else "limiet") in notice.output
    assert work.result is None
    work.stop_requested_at = work.updated_at
    assert delivery_outcome(work) is None


@pytest.mark.parametrize("state,error_code", [("failed", "incomplete_work"), ("failed", "budget_exceeded"), ("ambiguous", "internal_error")])
def test_automatic_failure_return_is_short_while_full_details_remain_saved(state, error_code):
    report = "Technisch verslag met bron en uitvoerstappen. " * 500
    work = SimpleNamespace(state=state, error_code=error_code, failure_report=report,
        title="De aansluiting controleren", stop_requested_at=None, result=None,
        updated_at=datetime(2026, 10, 21, tzinfo=UTC),
        spec=SimpleNamespace(work_id="work:private-internal-id", sha256="a" * 64))
    notice = delivery_outcome(work)
    assert isinstance(notice, WorkFailureNotice)
    assert notice.state == state and work.result is None
    assert len(notice.output) < 400
    assert report not in notice.output and work.failure_report == report
    assert "Vraag me" not in notice.output and "work:" not in notice.output
    if state == "ambiguous":
        assert "niet nog eens" in notice.output
    else:
        assert ("Nog open." if error_code == "incomplete_work" else "limiet") in notice.output
    assert work_failure_description("incomplete_work", report).endswith(report)


@pytest.mark.parametrize("state", ["failed", "ambiguous"])
def test_temporary_model_refusal_does_not_hide_real_execution_uncertainty(state):
    work = SimpleNamespace(state=state, error_code="provider_transient", failure_report=None,
        title="Example", stop_requested_at=None, result=None, updated_at=datetime(2026, 10, 30, tzinfo=UTC),
        spec=SimpleNamespace(work_id="work:one", sha256="a" * 64))
    notice = delivery_outcome(work)
    if state == "failed":
        assert "modeldienst" in notice.output and "nog niet af" in notice.output
        assert "Ik weet niet" not in notice.output
    else:
        assert "niet nog eens" in notice.output
    assert notice.state == state and work.result is None


def test_long_incomplete_work_report_preserves_concise_human_reason_and_strips_work_ids():
    report = (
        "Geen geregistreerde Eva GitHub App gevonden; open https://github.com/settings/apps om zelf in te loggen "
        "voor work:eva-chat:secret-id-123. "
        + ("Extra achtergronddetails over eerdere controles en logregels. " * 20)
    )
    work = SimpleNamespace(
        state="failed",
        error_code="incomplete_work",
        failure_report=report,
        title="GitHub-inloglink voorbereiden",
        stop_requested_at=None,
        result=None,
        updated_at=datetime(2026, 12, 1, tzinfo=UTC),
        spec=SimpleNamespace(work_id="work:private-internal-id", sha256="b" * 64),
    )
    notice = delivery_outcome(work)
    assert isinstance(notice, WorkFailureNotice)
    assert notice.state == "failed"
    assert len(notice.output) < 400
    assert "Nog open." in notice.output
    assert "https://github.com/settings/apps" in notice.output
    assert "Ik liep vast bij het uitvoeren" not in notice.output
    assert "work:" not in notice.output
    assert report not in notice.output


def test_short_report_gives_next_step_without_identifiers_or_claiming_success():
    work = SimpleNamespace(state="failed", error_code="incomplete_work",
        failure_report="Het concept staat klaar. Voor verzending ontbreekt het adres. work:internal-id",
        title="Brief work:internal-id", stop_requested_at=None, result=None,
        updated_at=datetime(2026, 12, 1, tzinfo=UTC),
        spec=SimpleNamespace(work_id="work:internal-id", sha256="d"*64))
    notice = delivery_outcome(work)
    assert isinstance(notice, WorkFailureNotice)
    assert notice.state == "failed" and work.result is None
    assert "adres" in notice.output and "Nog open." in notice.output
    assert "internal-id" not in notice.output


def test_private_status_explains_blocked_program_step_without_changing_delivery():
    from hashlib import sha256
    from eva.application.work_failure_notice import checked_explanation

    original = ("Mijn lokale controle liep vast bij het verwerken van het antwoord. "
                "Vanuit die controle is geen externe actie gestart. "
                "Eerdere handelingen staan daar los van.")
    work = SimpleNamespace(state="ambiguous", error_code="internal_error", title="Controle",
        error_fingerprint=None, execution_check=original, stop_requested_at=None,
        updated_at=datetime(2026, 12, 17, tzinfo=UTC),
        spec=SimpleNamespace(work_id="work:private", sha256="d"*64))
    prior = delivery_outcome(work)
    assert isinstance(prior, WorkFailureNotice) and original in prior.output
    assert checked_explanation(work) == original
    work.error_fingerprint = sha256(b"ConversationConflict:program requested an unadmitted subcall").hexdigest()
    assert "hulpmiddel" in (checked_explanation(work) or "")
    assert delivery_outcome(work) == prior
    work.execution_check = None
    assert checked_explanation(work) is None
    work.execution_check = "Andere controle"
    assert checked_explanation(work) == "Andere controle"


def test_deadline_before_dispatch_preserves_existing_receipt_and_requires_proof():
    from eva.application.work_failure_notice import PRE_CALL_DEADLINE
    from eva.contracts.canonical_json import canonical_sha256

    work = SimpleNamespace(state="needs_help", error_code="deadline_expired", title="Taak",
        call_id=None, error_fingerprint=canonical_sha256({"error": "deadline_expired"}),
        stop_requested_at=None, updated_at=datetime(2026, 12, 17, tzinfo=UTC),
        spec=SimpleNamespace(work_id="work:private", sha256="d"*64))
    original = delivery_outcome(work)
    assert isinstance(original, WorkFailureNotice)
    assert original.output == ("Over Taak: Het duurde te lang en de uitvoering is gestopt. "
                               "Een begonnen handeling kan al uitgevoerd zijn.")
    work.error_fingerprint = PRE_CALL_DEADLINE
    current = delivery_outcome(work)
    assert isinstance(current, WorkFailureNotice) and "niet gestart" in current.output
    work.call_id = "already-started"
    assert delivery_outcome(work) == original

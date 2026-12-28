"""An ordinary report can be cited across private channels without package authority."""

from datetime import UTC, datetime, timedelta
from tests.postgres.test_private_history_reply_search import _history, NOW

from dataclasses import replace

import pytest
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
from tests.postgres import test_owner_result_mail as fixtures
from tests.postgres.test_scheduled_failure_return import database as database


def test_reopen_report_in_telegram_for_new_private_followup(database, monkeypatch):
    subject = "Geef voor Studio Koraal een lijst mogelijke afnemers met bronnen."
    report = "Studio Licht opent een winkel. Bron https://licht.example/winkel"
    monkeypatch.setattr(fixtures, "TASK", subject)
    monkeypatch.setattr(fixtures, "ANSWER", report)
    old = fixtures._Work(database, "private-report-history", text=subject)
    old.finish(verify=True)
    service = old.reopen()
    telegram = replace(old.turn, principal_id="telegram:42", conversation_id="telegram:42",
        audience=old.turn.audience.private_person(principal_id="telegram:42"),
        message_id="telegram:42:45", text="Breid die lijst uit met twee andere bedrijven. Benader niemand.")
    old.journal.admit(telegram)
    result = service.execute("search", telegram, search={"query": "Koraal"}, request_key="find")
    assert [r["work_id"] for r in result["jobs"]] == [old.work_id]
    details = service.execute("get", telegram, work_id=old.work_id, request_key="inspect")
    assert details["work"]["result"]["output"] == report
    task = f"Herlees {old.work_id} en voeg twee andere bedrijven toe. Benader niemand."
    with pytest.raises(ValueError, match="same private conversation"):
        service.execute("digital", telegram, request_key="package", prior_work_id=old.work_id, task=task)
    accepted = service.execute("digital", telegram, request_key="report", prior_work_id=None, task=task)
    assert accepted["created"] and accepted["work"]["parent_work_id"] is None
    again = service.execute("digital", telegram, request_key="report", prior_work_id=None, task=task)
    assert not again["created"] and again["work"]["work_id"] == accepted["work"]["work_id"]
    stored = old.store.load(accepted["work"]["work_id"], **service._owner)
    assert type(stored.spec) is DelegatedDigitalWorkSpec
    assert stored.spec.task == task and stored.spec.source.conversation_id == telegram.conversation_id
    assert old.reopen().execute("get", telegram, work_id=old.work_id, request_key="read")["work"]["result"]["output"] == report


def test_private_history_local_dates_precede_limit_and_preserve_scope(database, monkeypatch):
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    exchange, caller, reader, *_ = _history(database, "private-history-window")
    # 22:00 UTC is midnight the following day here.
    day = datetime(2026, 8, 18, 22, tzinfo=UTC)
    for n in (-1, 0, 1, 2, 3, 4):
        exchange("day" + str(n), age=NOW - day - timedelta(days=n))
    exchange("other", principal="other-person", conversation="telegram:909",
             age=NOW - day - timedelta(hours=1))
    exchange("erased", erased_source=True, age=NOW - day - timedelta(hours=2))
    hits = reader.search_private_history(caller, "since:2026-08-19 warmtepomp before:2026-08-20",
                                         now=NOW, limit=1)
    assert [doc.occurred_at for doc, _ in hits] == ["2026-08-18T22:00:00Z"]

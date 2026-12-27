"""Private and household task views share bounded failure explanations."""
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import create_autospec

import pytest

from eva.adapters.postgres import household_work_destination as destination
from eva.adapters.postgres.delegated_work import StoredDelegatedWork
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.bootstrap.household_work import HouseholdWorkService


@pytest.mark.parametrize("code, expected", [
    ("provider_unavailable", "Een benodigde dienst was niet bereikbaar."),
    ("internal_error", "De uitvoering is technisch vastgelopen."),
    ("timed_out", "De uitvoering heeft de tijdslimiet bereikt."),
    (None, None),
    ("unknown_error", None),
])
def test_both_views_explain_same_failure_without_private_details(monkeypatch, code, expected):
    work = create_autospec(StoredDelegatedWork, instance=True, spec_set=True)
    work.configure_mock(spec=NS(work_id="work:test", generation=1, parent_task_id="task:root", task="Public question",
                     research=NS(question="Public question"), created_at="created", deadline="deadline"),
              title="Task", state="ambiguous", stop_requested_at=None,
              updated_at=datetime(2026, 10, 15, tzinfo=UTC), failure_report=None,
              result=None, usage=None, error_code=code, error_fingerprint="private-fingerprint", call_id="call:test")
    private = object.__new__(DelegatedWorkOwnerService)
    private._delivery_status_loader = None
    household = object.__new__(HouseholdWorkService)
    checks = []
    monkeypatch.setattr(household, "current", lambda: checks.append("authorized"))
    connection = object()
    store = NS(scope="fixture", _engine=NS(begin=lambda: nullcontext(connection)),
               _scope=lambda conn: checks.append("scoped") if conn is connection else pytest.fail("wrong connection"))
    monkeypatch.setattr(household, "store", store, raising=False)

    def no_destination(conn, scope, work_id):
        assert conn is connection and scope == "fixture" and work_id == "work:test"
        assert checks == ["authorized", "scoped"]
        return None

    monkeypatch.setattr(destination, "read_destination", no_destination)
    monkeypatch.setattr(destination, "delivery_status", no_destination)
    private_view = private._view(work)
    household_view = household.view(work)
    assert checks == ["authorized", "scoped"]
    assert household_view["parent_work_id"] is private_view["parent_work_id"] is None
    assert household_view["delivery_destination"] is None
    assert household_view["error_code"] == private_view["error_code"] == code
    assert household_view["failure_description"] == private_view["failure_description"]
    description = household_view["failure_description"]
    if expected is None:
        assert description is None
    else:
        assert isinstance(description, str) and description.startswith(expected)
        assert "voordat je hervat" in description
    assert "private-fingerprint" not in str(household_view)
    assert household_view["result"] is None


def test_household_authority_failure_prevents_failure_view(monkeypatch):
    household = object.__new__(HouseholdWorkService)
    def revoked():
        raise ValueError("revoked")
    monkeypatch.setattr(household, "current", revoked)
    with pytest.raises(ValueError, match="revoked"):
        household.view(NS())

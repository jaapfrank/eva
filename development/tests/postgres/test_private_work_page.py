"""Private history checks on an isolated PostgreSQL store, with no worker or provider."""
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import event

from eva.adapters.postgres.current_catalog import delegated_work_runs as runs
from eva.adapters.postgres.delegated_work import DelegatedWorkConflict, DelegatedWorkNotFound
from eva.contracts.canonical_json import canonical_sha256
from tests.postgres.test_delegated_work_store import principal_bindings
from tests.postgres.test_private_activity import prepared, read
from tests.postgres.test_private_work_return import start
from tests.postgres.test_scheduled_failure_return import database  # noqa: F401


def test_private_history_reads_one_work_page_and_authorizes_each_row(database, monkeypatch):
    x = prepared(database, "private-page-reads", monkeypatch)
    store = x.service.store
    specs = {}
    selected = []
    checked = []
    authorize = store._authorize_household_access

    def observe_work_query(conn, cursor, statement, params, context, many):
        if f"FROM {runs.fullname} " in " ".join(statement.split()) + " ":
            selected.append(conn.get_transaction())

    def observe_access(work, conn, **kwargs):
        authorize(work, conn, **kwargs)
        checked.append((work.spec.work_id, conn.get_transaction()))

    def check(offset=0):
        selected.clear()
        checked.clear()
        event.listen(database, "before_cursor_execute", observe_work_query)
        try:
            sources = read(x, source="work", offset=offset)["sources"]
            assert isinstance(sources, dict)
            page = sources["work"]
            assert isinstance(page, dict)
        finally:
            event.remove(database, "before_cursor_execute", observe_work_query)
        # All rows have the same timestamp. The work ID is the stable tie breaker.
        expected = sorted(specs, reverse=True)[offset:offset + 20]
        assert len(selected) == 1 and selected[0] is not None
        assert checked == [(key, selected[0]) for key in expected]
        assert not selected[0].is_active
        records = page["records"]
        assert isinstance(records, list)
        assert len(records) == len(expected)
        for row, key in zip(records, expected, strict=True):
            assert isinstance(row, dict)
            assert row["work_id"] == key
            assert row["source_sha256"] == canonical_sha256(specs[key].model_dump(mode="json"))
        assert page["next_offset"] == (offset + 20 if len(specs) > offset + 20 else None)

    monkeypatch.setattr(store, "_authorize_household_access", observe_access)
    check()
    for i in range(21):
        key = f"page-{i}"
        spec = start(x.service, replace(x.turn, message_id=key), key=key)
        specs[spec.work_id] = spec
        if len(specs) in {1, 20, 21}:
            check()
    check(20)


@pytest.mark.parametrize("field", ["owner_principal_id", "principal_binding_id", "audience"])
def test_private_page_rechecks_payload_after_sql_selection(database, monkeypatch, field):
    x = prepared(database, "private-page-" + field, monkeypatch)
    start(x.service, x.turn)
    store = x.service.store
    validate = store._validated

    def mismatched_payload(conn, row):
        work = validate(conn, row)
        value = "household" if field == "audience" else str(uuid4())
        return replace(work, spec=work.spec.model_copy(update={field: value}))

    monkeypatch.setattr(store, "_validated", mismatched_payload)
    with pytest.raises(DelegatedWorkNotFound):
        store.load_private_page(**x.service._owner, filters=tuple)


def test_empty_private_page_still_checks_current_binding(database, monkeypatch):
    x = prepared(database, "private-page-revoked", monkeypatch)
    with database.begin() as conn:
        conn.execute(principal_bindings.update().where(
            principal_bindings.c.principal_binding_id == x.service.principal_binding_id
        ).values(status="revoked"))
    with pytest.raises(DelegatedWorkConflict, match="binding is not current"):
        x.service.store.load_private_page(**x.service._owner, filters=tuple)

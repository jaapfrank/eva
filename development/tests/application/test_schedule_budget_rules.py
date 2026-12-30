"""Offline checks for the native reservations and private result budget."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

from sqlalchemy.dialects import postgresql

from eva.adapters.postgres.operational_timeline import TimelineScope
from eva.adapters.postgres.runtime_resource_usage import PostgresMemoryStorageBudget
from eva.adapters.postgres.scheduled_join import append_results
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_json_bytes


def test_storage_all_scopes_share_one_postgres_statement():
    budget = object.__new__(PostgresMemoryStorageBudget)
    budget._scope_value = TimelineScope.for_installation("t", "i")
    conn = Mock()
    conn.execute.return_value.one.return_value = (1, 5, 2, 10, 4, 20, 7, 35, 1)
    usage = budget._usage(conn, dict(principal_sha256="a" * 64, group_sha256="b" * 64, project_sha256="c" * 64))
    assert usage == (1, 5, 2, 10, 4, 20, 7, 35, 1)
    conn.execute.assert_called_once()
    sql = str(conn.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert sql.count("FILTER (WHERE") == 7


def test_combined_excerpt_preserves_unicode_escaping_and_redistributes_short_input():
    text = '🌊"\\\t\n\x01ü' * 4000
    sources = [{"work_id": str(i), "result": value, "result_sha256": "a" * 64,
                "title": "Levering", "independently_verified": False}
               for i, value in enumerate([text, "kort"])]
    result = append_results("A" * 8192, {"state": "ready", "total": 2, "result": sources})
    raw = result.rsplit("\n", 1)[1]
    first, second = json.loads(raw)
    assert canonical_json_bytes([first, second]) == raw.encode()
    assert first["excerpt_truncated"] and text.startswith(first["excerpt"])
    assert second["excerpt"] == "kort" and not second["excerpt_truncated"]
    assert 16377 <= len(result.encode()) <= 16384


def test_cancellation_tracks_cycles_and_resume_only_downstream():
    scheduler = Mock()
    scheduler._verified_request.side_effect = lambda data, digest: data

    def row(key, **data):
        return SimpleNamespace(thread_id=key, operation_id="work-" + key,
                               phase="stop_pending", request_payload=data, request_digest=b"")

    rows = [
        row("parent"),
        row("a", after_schedule_id=["parent", "c"]),
        row("b", after_work_id="work-a"),
        row("c", operation="resume", work_id="work-b"),
        row("sibling", after_schedule_id="parent"),
    ]
    assert engine().schedule_chain(scheduler, Mock(), rows, "a") == ["a", "b", "c"]
    scheduler._verified_request.assert_called()


def test_native_registrations_do_not_shadow_another_subsystem():
    from eva.adapters.local_tokenizer import native_text
    for extension in (engine(), native_text()):
        assert len(set(extension.__all__)) == len(extension.__all__)
    assert engine().initiative_validate_outcome is not engine().outcome_validate

"""Task context reads only bounded owner metadata, not delivery presentation."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import create_autospec
from uuid import uuid4

import pytest

from eva.adapters.postgres.delegated_work import DelegatedWorkConflict, PostgresDelegatedWorkStore
from eva.adapters.postgres.operational_timeline import external_timeline_scope
from eva.application.conversation import ConversationTurn
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService


NOW = datetime(2026, 9, 23, 12, tzinfo=UTC)


def setup(jobs):
    service = object.__new__(DelegatedWorkOwnerService)
    service.owner_principal_id, service.principal_binding_id = uuid4(), uuid4()
    service._private_bridge_principal_loader = None
    service._clock = lambda: NOW
    turn = ConversationTurn.private("tenant:test", "installation:test",
        str(service.owner_principal_id), "private:test", "message:test", "Hello",
        "2026-09-23T12:00:00Z")
    service.conversation_scope = external_timeline_scope(turn.tenant_id, turn.installation_id, "test")
    reads = []
    def list_owned(**kwargs):
        reads.append(kwargs)
        return jobs[:kwargs["limit"]]
    store = create_autospec(PostgresDelegatedWorkStore, instance=True)
    store.list_owned.side_effect = list_owned
    service.store = store
    service._delivery_status_loader = lambda _: pytest.fail("metadata must not load delivery status")
    service._view = lambda *a, **kw: pytest.fail("metadata must not build full task views")
    return service, turn, reads


def job(index, *, stopped=False):
    return NS(spec=NS(work_id=f"work:{index}", task="PRIVATE TASK", created_at="2026-09-23T11:59:00Z"),
              title=f"Title {index}", state="call_started", stop_requested_at=NOW if stopped else None,
              updated_at=NOW, retention_until=NOW + timedelta(days=1),
              result=NS(output="PRIVATE RESULT", completed_at=None))


def test_metadata_has_only_selection_fields_without_delivery_or_result_reads():
    service, turn, reads = setup([job(1), job(2, stopped=True)])
    metadata = {"created_at": "2026-09-23T11:59:00Z", "updated_at": NOW.isoformat(),
                "completed_at": None, "recent_outcome": False, "result_available": False}
    assert service.active_work_metadata(turn) == {"jobs": [
        {**metadata, "work_id": "work:1", "title": "Title 1", "state": "call_started", "stop_requested": False},
        {**metadata, "work_id": "work:2", "title": "Title 2", "state": "call_started", "stop_requested": True},
    ], "truncated": False}
    assert reads == [{"owner_principal_id": service.owner_principal_id,
                      "principal_binding_id": service.principal_binding_id, "limit": 21, "active_first": True}]


def test_metadata_caps_twenty_and_reports_truncation():
    service, turn, reads = setup([job(i) for i in range(25)])
    result = service.active_work_metadata(turn)
    assert len(result["jobs"]) == 20 and result["truncated"] is True
    assert reads[0]["limit"] == 21


def test_metadata_rejects_other_owner_before_reading():
    service, turn, reads = setup([job(1)])
    other = ConversationTurn.private(turn.tenant_id, turn.installation_id, str(uuid4()),
        turn.conversation_id, turn.message_id, turn.text, turn.occurred_at)
    with pytest.raises(DelegatedWorkConflict):
        service.active_work_metadata(other)
    assert reads == []


def test_metadata_does_not_swallow_revoked_store_authority():
    service, turn, reads = setup([])
    def revoked(**kwargs):
        raise DelegatedWorkConflict("owner binding revoked")
    service.store.list_owned = revoked
    with pytest.raises(DelegatedWorkConflict, match="revoked"):
        service.active_work_metadata(turn)


def test_normal_owner_list_still_uses_full_presentation(monkeypatch):
    from eva.adapters.postgres import scheduled_work
    service, turn, reads = setup([job(1)])
    planning = {"schedules": [], "truncated": False}
    monkeypatch.setattr(scheduled_work, "ScheduledOwnerWork", lambda owner: NS(list=lambda: planning))
    viewed = []
    service._view = lambda work, **kwargs: viewed.append((work, kwargs)) or {"delivery": "full-view"}
    result = service.execute("list", turn, request_key="normal-list")
    assert result["jobs"] == [{"delivery": "full-view"}]
    assert result["planning"] == planning
    assert viewed[0][1] == {"include_result": False, "turn": turn}


def test_latest_task_keeps_chronological_default():
    service, turn, reads = setup([job(1)])
    assert service.latest_work_id(turn) == "work:1"
    assert "active_first" not in reads[0]
    assert reads[0]["limit"] == 1

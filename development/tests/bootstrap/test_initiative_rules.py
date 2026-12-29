"""No external calls. Check per-person reservations and private input scope."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from eva.application import household_head_settings, task_runtime
from eva.bootstrap.eva_heartbeat_runtime import _build_calendar_reader


@pytest.fixture
def calendar(monkeypatch, tmp_path):
    from eva.operations import appliance_mcp_gateway, personal_briefing_daemon

    roster = SimpleNamespace(state_file=tmp_path / "members", lookups=0, reads=[], members=[
        {"principal_id": "a", "status": "active", "display_name": "A"},
        {"principal_id": "b", "status": "active", "display_name": "B"},
    ])
    roster.state_file.touch()

    def status():
        roster.lookups += 1
        return {"members": roster.members}

    def collect(member, *, now_local, days, personal_only, unique_display):
        roster.reads.append((member["principal_id"], days, personal_only, unique_display))
        return [{"uid": member["principal_id"], "summary": "Afspraak", "start": now_local.isoformat()}]

    roster.status = status
    monkeypatch.setattr(household_head_settings, "HouseholdHeadSettings", lambda settings: roster)
    monkeypatch.setattr(appliance_mcp_gateway, "UniversalIntegrationHub", lambda root: object())
    monkeypatch.setattr(personal_briefing_daemon, "PersonalBriefingService",
                        lambda root, hub: SimpleNamespace(collect_member_events=collect))
    return _build_calendar_reader(tmp_path, tmp_path), roster, datetime(2026, 12, 12, 12, tzinfo=UTC)


def test_quiet_ticks_skip_household_and_calendar(calendar):
    read, roster, now = calendar
    appointments = [s for s in range(60) if read("a", now + timedelta(seconds=s))]
    assert appointments == [0, 30]
    assert roster.lookups == 2
    assert roster.reads == [("a", 2, True, True)] * 2


def test_revalidate_on_revoke_retry_and_clock_change(calendar):
    read, roster, now = calendar
    assert read("a", now)
    roster.members[0]["status"] = "inactive"
    assert read("a", now + timedelta(seconds=1)) == []
    later = now + timedelta(seconds=30)
    assert read("a", later) == []
    assert len(roster.reads) == 1
    roster.members[0].update(status="active", display_name=" b ")
    assert read("a", later)
    assert read("b", later)
    assert read("a", now)
    assert roster.lookups == 5
    assert roster.reads[1:] == [(p, 2, True, False) for p in "aba"]


def test_concurrent_ticks_make_single_reservation(calendar):
    read, roster, now = calendar
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: read("a", now), range(32)))
    assert sum(map(bool, results)) == roster.lookups == len(roster.reads) == 1


def test_review_drops_only_silent_history_and_clock_noise():
    history = [
        {"disposition": "silence", "initiative_status": None, "next_attention": None},
        {"disposition": "silence", "initiative_status": None, "next_attention": "later"},
        {"disposition": "respond"},
    ]
    payload = {
        "review_window": 10,
        "private_capability_context": {"observed_at": "old", "source": "local"},
        "life_context": {
            "observed_at_utc": "old", "local_time": "2026-07-14T12:23:34+02:00",
            "ordinary_work": {"as_of": "old", "available": True},
            "own_orientation_history": history,
        },
    }
    original = deepcopy(payload)
    assert task_runtime.engine().initiative_review_sources(payload) == {
        "private_capability_context": {"source": "local"},
        "life_context": {
            "local_date": "2026-07-14", "utc_offset_seconds": 7200,
            "ordinary_work": {"available": True}, "own_orientation_history": history[1:],
        },
    }
    assert payload == original


def test_mail_only_reserves_when_active_and_skips_query_during_cooldown():
    from threading import Lock

    queries, reads = [], []

    def triggers(**filters):
        queries.append(filters)
        return [] if len(queries) == 1 else [object()]

    worker = SimpleNamespace(
        _agentmail_owner_principal_id="owner",
        _agentmail_reader=lambda limit: reads.append(limit) or [],
        _last_mail_poll=None,
        _mail_poll_interval=120,
        _state_lock=Lock(),
        store=SimpleNamespace(list_triggers=triggers),
    )
    now = datetime(2026, 12, 12, 12, tzinfo=UTC)
    for seconds in range(122):
        task_runtime.engine().mail(worker, now + timedelta(seconds=seconds), [])
    assert len(queries) == 3
    assert reads == [5, 5]
    assert worker._last_mail_poll == now + timedelta(seconds=121)

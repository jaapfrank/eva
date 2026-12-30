"""A single local day for the clock, personal reminders and retained history."""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from eva.adapters.model.private_conversation_followup import _clock_context
from eva.adapters.postgres.people_memory_overview import private_history_window
from eva.application.cron_schedule import configured_timezone, resolve_timezone
from eva.bootstrap import eva_heartbeat_runtime, private_followup
from eva.bootstrap.family_board_context import local_time


@pytest.mark.parametrize("configured,legacy,system,expected", [
    (" Asia/Tokyo ", "America/Toronto", "UTC", "Asia/Tokyo"),
    ("", "America/Toronto", "UTC", "America/Toronto"),
    ("Unknown/Zone", "UTC", "Asia/Tokyo", "UTC"),
    ("../invalid", " ", "Asia/Tokyo", "Asia/Tokyo"),
    ("", "", "", "Europe/Amsterdam"),
    ("Bad/Zone", "/absolute", "Bad/Zone", "Europe/Amsterdam"),
])
def test_configured_zone_precedence(monkeypatch, configured, legacy, system, expected):
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", configured)
    monkeypatch.setenv("EVA_TIMEZONE", legacy)
    monkeypatch.setenv("TZ", system)
    assert configured_timezone().key == expected
    assert resolve_timezone("Pacific/Auckland").key == "Pacific/Auckland"
    with pytest.raises(ValueError):
        resolve_timezone("Unknown/Zone")


def test_board_memory_and_followup_share_the_same_midnight(monkeypatch):
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Asia/Tokyo")
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    monkeypatch.setattr(private_followup, "guest_present", lambda: False)
    now = datetime(2026, 12, 14, 15, 5, tzinfo=UTC)
    local, _ = _clock_context({"as_of": "2026-12-14T15:05:00Z",
                               "sources": [{"occurred_at": "2026-12-14T14:00:00Z"}]})
    assert local.isoformat() == local_time(now).isoformat() == "2026-12-15T00:05:00+09:00"
    assert not private_followup.private_window_open(now)
    assert private_history_window("boek since:2026-12-15") == ("boek", {"since": "2026-12-14T15:00:00Z"})


def test_heartbeat_passes_installed_zone_to_calendar_and_schedules(monkeypatch, tmp_path):
    from eva.application import household_head_settings
    from eva.operations import appliance_mcp_gateway, personal_briefing_daemon

    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Asia/Tokyo")
    now = datetime(2026, 12, 14, 15, 5, tzinfo=UTC)
    member = {"principal_id": "test", "status": "active", "display_name": "A"}
    roster = SimpleNamespace(state_file=tmp_path / "members", status=lambda: {"members": [member]})
    roster.state_file.touch()
    monkeypatch.setattr(household_head_settings, "HouseholdHeadSettings", lambda settings: roster)
    calls = []
    hub = SimpleNamespace(run_due_scheduled_automations=lambda tz_name: calls.append(tz_name))
    monkeypatch.setattr(appliance_mcp_gateway, "UniversalIntegrationHub", lambda root: hub)

    def collect(member, *, now_local, **kwargs):
        calls.append(now_local.isoformat())
        return []

    monkeypatch.setattr(personal_briefing_daemon, "PersonalBriefingService",
                        lambda root, hub: SimpleNamespace(collect_member_events=collect))
    reader = eva_heartbeat_runtime._build_calendar_reader(tmp_path, tmp_path)
    hooks = eva_heartbeat_runtime._build_house_hooks(tmp_path)
    assert reader is not None and hooks is not None
    reader("test", now)
    hooks(now)
    assert calls == ["2026-12-15T00:05:00+09:00", "Asia/Tokyo"]


def test_recent_activity_and_household_agree_on_legacy_zone(monkeypatch):
    from eva.bootstrap.recent_activity import activity_window
    from datetime import UTC, datetime

    monkeypatch.delenv("EVA_CONVERSATION_TIMEZONE", raising=False)
    monkeypatch.setenv("EVA_TIMEZONE", "Asia/Tokyo")
    start, _, _, zone = activity_window(datetime(2026, 12, 14, 16, tzinfo=UTC), "2026-12-15")
    assert zone == "Asia/Tokyo" and start == datetime(2026, 12, 14, 15, tzinfo=UTC)

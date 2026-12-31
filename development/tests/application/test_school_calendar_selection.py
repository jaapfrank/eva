"""Synthetic schedule and snapshot boundaries, no browser or network."""
from datetime import datetime, UTC
import json

from eva.adapters.connectors import somtoday
from eva.bootstrap.school_day import day_facts
from eva.operations.ics_rrule_parser import parse_ics_events
from tests.application.test_school_day import school as school


def _entry(*lines):
    return "\r\n".join(["BEGIN:VEVENT", *lines, "END:VEVENT", ""])


def test_cancelled_slot_without_start_and_moved_slot_across_spring_dst():
    series = _entry("UID:lesson", "DTSTART;TZID=Europe/Amsterdam:20260327T080000",
                    "RRULE:FREQ=DAILY;COUNT=5", "EXDATE:20260328T070000Z")
    cancellation = _entry("UID:lesson", "RECURRENCE-ID:20260329T060000Z", "STATUS:CANCELLED")
    moved = _entry("UID:lesson", "RECURRENCE-ID:20260330T060000Z",
                   "DTSTART;TZID=Europe/Amsterdam:20260330T093000")
    independent = _entry("UID:other", "DTSTART:20260329T060000Z")
    events = parse_ics_events(cancellation + series + moved + independent,
                              now=datetime(2026, 3, 27, tzinfo=UTC))
    assert [(e["uid"], e["start_iso"]) for e in events] == [
        ("lesson", "2026-03-27T08:00:00+01:00"),
        ("other", "2026-03-29T08:00:00+02:00"),
        ("lesson", "2026-03-30T09:30:00+02:00"),
        ("lesson", "2026-03-31T08:00:00+02:00"),
    ]


def test_monthly_ordinals_count_earlier_slots_and_preserve_local_midnight():
    series = _entry("UID:school", "DTSTART;VALUE=DATE:20260901",
                    "RRULE:FREQ=MONTHLY;BYDAY=1MO,-1FR,1MO;COUNT=5")
    events = parse_ics_events(series, now=datetime(2026, 10, 1, tzinfo=UTC), days=70)
    assert [row["start"] for row in events] == ["2026-10-05", "2026-10-30", "2026-11-02"]
    assert all(row["all_day"] and row["start_time"] == "" for row in events)


def test_yearly_clamps_leap_day_and_until_is_inclusive():
    series = _entry("UID:year", "DTSTART;VALUE=DATE:20240229",
                    "RRULE:FREQ=YEARLY;UNTIL=20260228")
    assert [e["start"] for e in parse_ics_events(series, now=datetime(2026, 2, 24, tzinfo=UTC))] == ["2026-02-28"]
    assert not parse_ics_events(series, now=datetime(2027, 2, 24, tzinfo=UTC))


def test_changed_roster_replaces_old_lesson_and_keeps_unknown_date_uncertain(school):
    cfg, _, member, _ = school
    now = datetime(2026, 12, 31, 23, 10, tzinfo=UTC)
    for room in ("old", "new"):
        lessons = [{"when": "onbekend", "subject": "Drama"},
                   {"when": "vandaag 09:00", "subject": "Dans", "room": room},
                   {"when": "vandaag 09:00", "subject": "Sport"},
                   {"when": "31 december 14:15", "subject": "Past"}]
        somtoday.publish(member[0], cfg, {"sections": ["lessons"], "lessons": lessons}, now)
    facts = day_facts(member, now)
    assert facts is not None
    visible = facts["lessons"]
    assert [row["subject"] for row in visible] == ["Dans", "Sport", "Drama"]
    assert visible[0]["room"] == "new" and visible[-1]["date_unverified"] is True


def test_grade_identity_survives_local_school_year_and_duplicate_corrections(tmp_path):
    cfg = {"student": "Sam", "principal": "student", "binding": "bound"}
    now = datetime(2026, 12, 31, 23, 10, tzinfo=UTC)
    def publish(*rows):
        somtoday.publish(tmp_path, cfg, {"sections": ["grades"], "grades": list(rows)}, now)
        return json.loads((tmp_path / "school.json").read_bytes())["new_grade_indices"]

    old = {"subject": "Latijn", "result": "8,0", "when": "gisteren"}
    current = dict(old, when="31 december 2026", result="8.0")
    new = dict(old, when="vandaag", result="7")
    assert publish(old, old) == []
    assert publish(current) == []
    assert publish(current, new) == [1]
    assert publish(current, dict(new, result="8")) == []

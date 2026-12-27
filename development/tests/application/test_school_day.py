from datetime import datetime, timedelta, UTC
import json
from unittest.mock import Mock

import pytest

from eva.adapters.connectors import somtoday as source
from eva.application.memory_audience import MemoryAudience
from eva.application.telegram_ingress import TelegramInboundMessage
from eva.bootstrap import family_life, private_followup, school_day
from eva.bootstrap.telegram_ingress import InProcessLivingCoreTurnAdapter


@pytest.fixture
def school(tmp_path, monkeypatch):
    (tmp_path / "profile").mkdir(mode=0o700)
    cfg = {"enabled": True, "sync": True, "student": "Sam", "principal": "person:student",
           "binding": "bound", "directory": str(tmp_path)}
    file = tmp_path / "family.json"
    file.write_text(json.dumps({"school": cfg}))
    monkeypatch.setenv("EVA_FAMILY_LIFE_FILE", str(file))
    monkeypatch.setattr(private_followup, "guest_present", lambda: False)
    member = tmp_path, "person:student", "Sam", "telegram:888", "bound"
    monkeypatch.setattr(family_life, "_member", lambda *args: member)
    data = {"sections": ["work", "grades", "lessons"],
            "lessons": [{"when": "morgen 09.30", "subject": "Frans"}],
            "work": [{"subject": "Engels", "kind": "Toets", "detail": "Unit 1", "when": "vandaag"}],
            "grades": [{"subject": "Rekenen", "result": "7,3", "weight": "2", "average": "7,9"}]}
    now = datetime.now(UTC).replace(microsecond=0)
    source.publish(tmp_path, cfg, data, now)
    return cfg, data, member, now


def test_private_school_source_bound_and_fresh(school):
    cfg, data, member, now = school
    file = member[0] / "school.json"
    assert file.stat().st_mode & 0o777 == 0o600
    facts = school_day.day_facts(member, now)
    assert facts is not None
    assert facts["current"] and "Engels" in str(facts)
    assert "7,3" not in str(facts) and "Rekenen" not in str(facts)
    for index in (1, 2, 4):
        other = list(member)
        other[index] = "other"
        assert school_day.snapshot(other, now) is None
    for minutes in (-1, 91):
        assert school_day.snapshot(member, now + timedelta(minutes=minutes)) == {}
    source.publish(member[0], cfg, {}, now)
    assert school_day.snapshot(member, now) == {} and b"Rekenen" not in file.read_bytes()


@pytest.mark.parametrize("command,expected,hidden", [
    ("/school", "gemiddelde school 7,9", "niets te doen"), ("/rooster", "Frans", "Engels"),
    ("/huiswerk", "Unit 1", "7,3"), ("/cijfers", "weging 2", "Unit 1"),
    ("/cijfers Rekenen", "gemiddelde school 7,9", "Unit 1"),
    ("Eva, wat zijn mijn cijfers voor rekenen?", "7,3", "Unit 1"),
    ("Laat me mijn cijfers zien", "7,3", "Unit 1")])
@pytest.mark.parametrize("stream", [True, False])
def test_private_school_embedded(school, command, expected, hidden, stream, monkeypatch):
    cfg, data, member, now = school
    runtime = Mock()
    api = InProcessLivingCoreTurnAdapter(runtime, tenant_id="test", installation_id="install")
    def reply(sender):
        msg = TelegramInboundMessage(1, str(sender), 11, sender, now, command)
        method = api.respond_stream if stream else api.respond
        return method(msg, principal_id=member[1],
                      audience=MemoryAudience.private_person(principal_id=member[1]),
                      **({"on_delta": lambda s: None} if stream else {}))
    report = reply(888)
    assert report.ephemeral and expected in report.text and hidden not in report.text
    assert "geen persoonlijk" in reply(889).text
    monkeypatch.setattr(private_followup, "guest_present", lambda: True)
    assert "geen persoonlijk" in reply(888).text
    runtime.respond.assert_not_called()
    runtime.after_response.assert_not_called()
    assert runtime.admit_turn_audience.call_count == 3


@pytest.mark.parametrize("bad", [{"notes": "private"}, {"detail": "https://example.net"},
                                   {"when": "woensdag\nrest"}, {"subject": 5}])
def test_school_bad_record(school, bad):
    cfg, data, member, now = school
    data["work"][0].update(bad)
    assert not source.valid_snapshot(data)
    source.publish(member[0], cfg, data, now)
    assert school_day.snapshot(member, now) == {}


def test_school_partial_and_wrong_origin(school):
    cfg, data, member, now = school
    source.publish(member[0], cfg, {"sections": ["work"], "work": []}, now)
    out = school_day.overview(school_day.snapshot(member, now), "/school")
    assert "Geen opdrachten zichtbaar" in out and "cijfers niet controleren" in out
    assert source.portal("https://leerling.somtoday.nl/")
    for link in ("https://somtoday.nl.example.org", "https://somtoday.nl@site.nl", "http://somtoday.nl"):
        assert not source.portal(link)


def test_school_replies_exclude_results_and_require_explicit_selection(school):
    from eva.adapters.connectors.telegram import TelegramBotApiAdapter
    _, _, member, now = school
    report = school_day.overview(school_day.snapshot(member, now), "/school")
    chat = {"type": "private", "id": 888}
    def quote(selected):
        msg = {"chat": chat, "from": {"id": 888, "is_bot": False}, "text": "Overhoor me",
               "date": 222, "message_id": 45, "reply_to_message": {
                   "chat": chat, "from": {"id": 555, "is_bot": True}, "text": report,
                   "date": 221, "message_id": 44}}
        if selected:
            msg["quote"] = {"text": selected}
        return TelegramBotApiAdapter._parse_updates([{"update_id": 1, "message": msg}],
                                                   bot_id="555")[0].reply_context
    assert quote(None) is None and quote("7,3") is None
    item = quote("Unit 1")
    assert item is not None and item.text == "Unit 1"


def test_school_does_not_use_locked_removed_or_disabled_profile(school):
    cfg, data, member, now = school
    profile = member[0] / "profile"
    lock = profile / "SingletonLock"
    lock.symlink_to("busy")
    assert school_day.snapshot(member, now) == {}
    lock.unlink()
    assert school_day.snapshot(member, now)
    cfg.update(sync=False)
    (member[0] / "family.json").write_text(json.dumps({"school": cfg}))
    assert school_day.snapshot(member, now) == {}
    profile.rmdir()
    assert school_day.snapshot(member, now) == {}


def test_only_selected_student(school):
    page = Mock(url="https://leerling.somtoday.nl/")
    for labels, expected in ((["Sam"], True), (["Sam Else"], False), (["Sam", "Else"], False), ([], False)):
        page.locator.return_value.all_inner_texts.return_value = labels
        assert source.student_visible(page, "Sam") is expected


def test_long_overview_never_splits_a_result(school):
    _, data, member, now = school
    data["work"][0]["detail"] = "taak " * 43 + "eind"
    data["work"] *= 20
    out = school_day.overview({**data, "checked_at": now.isoformat()}, "/huiswerk")
    assert len(out) < 4000 and "deel past" in out and out.count("eind") == out.count("Engels")


def test_refresh_is_bounded_and_only_for_a_current_student(school, monkeypatch):
    from threading import Event
    from eva.application.household_head_settings import HouseholdHeadSettings
    cfg, _, member, now = school
    cfg["sync"] = True
    (member[0] / "family.json").write_text(json.dumps({"school": cfg}))
    rows = [{"status": "active", "role": "gezin", "principal_id": member[1],
             "principal_binding_id": member[4], "display_name": member[2]}]
    monkeypatch.setattr(HouseholdHeadSettings, "status", lambda *a, **k: {"members": rows})
    read = Event()
    calls = []
    monkeypatch.setattr(school_day, "_run_reader", lambda c: (calls.append(c), read.set()))
    tick = school_day.school_hook(member[0])
    noon = now.replace(hour=12)
    tick(noon.replace(hour=1))
    assert not calls
    tick(noon)
    assert read.wait(2)
    tick(noon + timedelta(minutes=10))
    assert calls == [cfg]


def test_private_grades_in_ordinary_dutch_and_no_inferred_mean(school, monkeypatch):
    cfg, data, member, now = school
    data["grades"] += [
        {"subject": "Frans", "result": "V", "when": "8 december"},
        {"subject": "Rekenen", "result": "8,5", "average": "7,9"},
        {"subject": "Frans", "result": "8,1", "when": "9 december"}]
    source.publish(member[0], cfg, data, now)
    from eva.application.conversation import ConversationTurn

    def request(text):
        turn = ConversationTurn.private("tenant", "installation", member[1], member[3], "q", text,
                                        now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        return school_day.private_report(Mock(), turn)

    all_grades = request("Wat zijn mijn cijfers?")
    assert all_grades and all_grades.count("gemiddelde school 7,9") == 1
    assert all_grades.index("8 december") < all_grades.index("9 december") < all_grades.index("7,3")
    result = request("Hoe sta ik voor Frans?")
    assert result and "V  ·  8 december" in result and "8,1" in result
    assert "gemiddelde" not in result and "Rekenen" not in result
    assert request("Hoe sta ik voor de klas?") is None
    assert request("Ik wil cijfers leren") is None
    unknown = request("/cijfers Engels")
    assert unknown and "Dat vak" in unknown and "7,3" not in unknown
    source.publish(member[0], cfg, {}, now)
    assert request("Hoe sta ik voor de klas?") is None
    data["grades"][0]["subject"] = "Ned."
    source.publish(member[0], cfg, data, now)
    assert "7,3" in (request("/cijfers Ned.") or "")
    monkeypatch.setattr(private_followup, "guest_present", lambda: True)
    denied = request(f"/cijfers_2_{int(now.timestamp())}_1")
    assert denied and "geen persoonlijk" in denied and "7,3" not in denied


def test_results_all_pages_complete_and_separate_subjects(school):
    _, data, _, now = school
    rows = [{"subject": "Taal en cultuur", "result": f"score-{i:02d}", "weight": "🎶"*56,
             "when": "8 december", "average": "7,1" if i % 2 else "7,9"} for i in range(80)]
    rows[-1] = dict(rows[-1], subject="Zang", result="Buiten selectie")
    doc = {**data, "grades": rows, "checked_at": now.isoformat()}
    assert source.valid_snapshot(doc)
    output = []
    command = "/cijfers taal en cultuur"
    for _ in range(80):
        result = school_day.overview(doc, command)
        assert len(result.encode("utf-16-le")) <= 2 * 4096
        assert "Taal en cultuur" in result and "RESULTATEN PER VAK" in result
        output.append(result)
        if "Verder met " not in result:
            break
        command = result.split("Verder met ")[1].splitlines()[0]
    assert 1 < len(output) < 80
    updated = {**doc, "checked_at": (now + timedelta(minutes=45)).isoformat()}
    assert "opnieuw" in school_day.overview(updated, command)
    combined = "".join(output)
    assert all(combined.count(r["result"]) == 1 for r in rows[:-1])
    assert "Buiten selectie" not in combined
    assert combined.count("gemiddelde school 7,9") == 40
    assert combined.count("gemiddelde school 7,1") == 39
    assert len(command) < 32 and " " not in command and "taal" not in command
    for cmd in (command.replace(command.split("_")[1], str(n), 1) for n in (0, 99)):
        assert "pagina bestaat niet" in school_day.overview(doc, cmd)


def test_private_school_day_prioritizes_upcoming_and_keeps_raw_report(school):
    cfg, data, member, _ = school
    now = datetime(2026, 12, 14, 8, 10, tzinfo=UTC)
    data["lessons"] = [
        {"subject": "Al geweest", "when": "14 december 08:15 - 09:00"},
        {"subject": "Later", "when": "morgen 09:00"},
        {"subject": "Nog onduidelijk", "when": "week 50"},
        {"subject": "Straks", "when": "ma 14 dec. 09.30"}]
    data["work"] = [dict(data["work"][0], kind="Huiswerk", detail=f"Opdracht {i}") for i in range(12)]
    data["work"] += [dict(data["work"][0], when="16-12-2026", kind="Toets", detail="Werkwoorden"),
                     dict(data["work"][0], when="13-12-2026", kind="Toets", detail="Eerdere toets")]
    source.publish(member[0], cfg, data, now)
    facts = school_day.day_facts(member, now)
    assert facts and [r["subject"] for r in facts["lessons"]] == ["Straks", "Later", "Nog onduidelijk"]
    assert facts["lessons"][-1]["date_unverified"]
    assert len(facts["work"]) == 8 and facts["work"][-1]["detail"] == "Werkwoorden"
    assert "Eerdere toets" not in str(facts) and "7,3" not in str(facts)
    doc = school_day.snapshot(member, now)
    summary = school_day.overview(doc, "/school", now=now)
    assert "Werkwoorden" in summary and "week 50 (?)" in summary
    assert "Al geweest" not in summary and "Eerdere toets" not in summary
    assert "Al geweest" in school_day.overview(doc, "/rooster", now=now)
    assert "Eerdere toets" in school_day.overview(doc, "/huiswerk", now=now)


def test_school_dates_use_local_check_day_even_after_midnight(school):
    cfg, data, member, _ = school
    checked = datetime(2026, 12, 31, 22, 30, tzinfo=UTC)
    later = checked + timedelta(hours=1)
    data["lessons"] = [{"when": when, "subject": when} for when in [
        "vandaag", "morgen 08:30", "1 januari 08:15", "2027-01-02", "31 december", "ma 1 jan 2027",
        "31 februari", "12 maart"]]
    source.publish(member[0], cfg, data, checked)
    facts = school_day.day_facts(member, later)
    assert facts and [r["when"] for r in facts["lessons"][:3]] == ["1 januari 08:15", "morgen 08:30", "2027-01-02"]
    assert all(r["date_unverified"] for r in facts["lessons"][3:]) and len(facts["lessons"]) == 6
    assert "vandaag" not in str(facts) and "31 december" not in str(facts)
    for command in ("/school", "/rooster"):
        out = school_day.overview(school_day.snapshot(member, later), command, now=later)
        assert "01-01-2027 08:30" in out and "morgen 08:30  ·" not in out


def test_reopen_after_login_refreshes_on_next_tick_even_between_two_ticks(school, monkeypatch):
    from eva.application.household_head_settings import HouseholdHeadSettings
    from types import SimpleNamespace
    import os
    cfg, data, member, now = school
    root = member[0]
    rows = [{"status": "active", "role": "gezin", "principal_id": member[1],
             "principal_binding_id": member[4], "display_name": member[2]}]
    monkeypatch.setattr(HouseholdHeadSettings, "status", lambda *a, **k: {"members": rows})
    calls = []
    monkeypatch.setattr(school_day, "_run_reader", calls.append)
    monkeypatch.setattr("threading.Thread", lambda target, args, **kw: SimpleNamespace(start=lambda: target(*args)))
    tick = school_day.school_hook(root)
    noon = now.replace(hour=12)
    tick(noon)
    lock = root / "profile" / "SingletonLock"
    lock.symlink_to("busy")
    tick(noon + timedelta(minutes=1))
    assert calls == [cfg] and school_day.snapshot(member, now) == {}
    lock.unlink()
    tick(noon + timedelta(minutes=2))
    assert calls == [cfg, cfg]
    marker = root / "login-started"
    marker.touch()
    stamp = (root / "school.json").stat().st_mtime_ns + 1000000000
    os.utime(marker, ns=(stamp, stamp))
    assert school_day.snapshot(member, now) == {}
    # A previous read finishing after a new login must not reactivate the old snapshot.
    source.publish(root, cfg, data, now)
    assert school_day.snapshot(member, now) == {}
    source.publish(root, {**cfg, "login": source.login_generation(root)}, data, now)
    assert school_day.snapshot(member, now)
    guest = True
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: guest)
    # The hook captured its dependency at setup. Rebuild to emulate restarting during login.
    tick = school_day.school_hook(root)
    tick(noon + timedelta(minutes=3))
    assert calls == [cfg, cfg]
    guest = False
    import fcntl
    with (root / "reader.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        tick(noon + timedelta(minutes=4))
        assert calls == [cfg, cfg]
    tick(noon + timedelta(minutes=5))
    tick(noon + timedelta(minutes=6))
    assert calls == [cfg, cfg, cfg]
    marker.touch()
    tick(noon + timedelta(minutes=7))
    assert len(calls) == 4
    rows.clear()
    tick(noon + timedelta(minutes=55))
    assert len(calls) == 4 and b"Rekenen" not in (root / "school.json").read_bytes()


def test_parent_view_validates_date_and_start_time():
    day = datetime(2026, 12, 14).date()
    assert source._same_date("maandag 14 december", day)
    assert source._same_date("ma 14 dec. 2026", day)
    assert not source._same_date("dinsdag 14 december", day)
    assert not source._same_date("maandag 14 december 2025", day)
    assert not source._same_date("maandag 15 december", day)
    rows = source._lessons([[("A", "1e 8:30–09:20", "L1", True),
                              ("B", "24:00", None, True),
                              ("C", "Toets 10:30", "L2", True)]], day)
    assert [r["when"] for r in rows] == ["2026-12-14 08:30", "2026-12-14 10:30"]


def test_parent_view_binds_portal_name_and_separates_average_only_subjects(school):
    cfg, data, member, now = school
    data["grades"].append({"subject": "Frans", "average": "6,9"})
    source.publish(member[0], cfg, data, now)
    doc = school_day.snapshot(member, now)
    result = school_day.overview(doc, "/cijfers")
    assert "1 zichtbaar resultaat" in result and "Frans  ·  gemiddelde school 6,9" in result
    assert "Alleen het vakgemiddelde" in school_day.overview(doc, "/cijfers Frans")
    assert "gemiddelde school 6,9" in school_day.overview(doc, "/school")
    assert "6,9" not in str(school_day.day_facts(member, now))
    cfg["portal_name"] = "Sam Two"
    (member[0] / "family.json").write_text(json.dumps({"school": cfg}))
    assert school_day.snapshot(member, now) == {}


def test_long_parent_week_has_every_row_with_no_partial_task_on_following_pages(school):
    cfg, data, member, now = school
    data["lessons"] = [dict(subject=f"Les {i:02d}", when="morgen 09:00", room="Zaal " * 9 + "B") for i in range(70)]
    data["work"] = [dict(subject=f"Vak {i:02d}", detail="Taak " * 202 + f"einde {i:02d}", kind="Toets",
                         when="morgen") for i in range(12)]
    source.publish(member[0], cfg, data, now)
    doc = school_day.snapshot(member, now)
    facts = school_day.day_facts(member, now)
    assert facts and len(facts["work"][0]["detail"]) == 220
    assert facts["work"][0]["detail"].endswith("…")
    for cmd, rows in (("/rooster", data["lessons"]), ("/huiswerk", data["work"])):
        pages = []
        for _ in range(20):
            page = school_day.overview(doc, cmd)
            pages.append(page)
            assert len(page.encode("utf-16-le")) <= 8192
            assert "7,3" not in page
            if "Verder met " not in page:
                break
            cmd = page.split("Verder met ")[1].splitlines()[0]
        assert len(pages) > 1
        for row in rows:
            matching = [page for page in pages if row["subject"] in page]
            assert len(matching) == 1 and row.get("detail", "") in matching[0]
        changed = {**doc, "checked_at": (now + timedelta(minutes=5)).isoformat()}
        assert "opnieuw" in school_day.overview(changed, cmd)


def test_model_sees_facts_and_personal_view_without_a_programmed_response(school, monkeypatch):
    from dataclasses import replace
    from tests.model.test_private_contact_payload import _partial
    from tests.model.test_pydantic_conversation_model import NOW, _identity, _phase_transport_adapter, _turn
    from eva.application.conversation import RecentConversationMessage

    cfg, data, member, now = school
    root = member[0]
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(root))
    data["grades"] = [{"subject": "Latijn", "when": "2026-03-12", "result": "5,2"},
                      {"subject": "Engels", "when": "2026-03-11", "result": "8,6"},
                      *data["grades"]]
    now += timedelta(minutes=2)
    source.publish(root, cfg, data, now)
    before_consent = school_day.day_facts(member, now)
    assert before_consent is not None and "grades" not in before_consent
    cfg.update(share_with_eva=True, family_view="Een persoonlijke voorkeur")
    (root / "family.json").write_text(json.dumps({"school": cfg}))
    facts = school_day.day_facts(member, now)
    assert facts is not None
    assert facts["averages"] == {"Rekenen": "7,9"}
    assert [g.get("new", False) for g in facts["grades"]] == [True, True, False]
    assert school_day.day_facts((*member[:-1], "another"), now) is None
    model, _, requests, _ = _phase_transport_adapter(root, monkeypatch, [("final_answer", ("Hoi!",))])
    model.generate(replace(_turn(), text="Hoi, Eva!"), _identity(), _partial(),
                   (RecentConversationMessage("Gezinscontext", json.dumps({"school": facts}), NOW),))
    prompt = requests[0]["instructions"]
    assert all(v in prompt for v in ("8,6", "5,2", "7,9", "Een persoonlijke voorkeur", "officiële gemiddelden"))
    assert "legacy_displays" not in prompt and "feliciteer" not in prompt.casefold()

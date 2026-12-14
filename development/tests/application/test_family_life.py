"""Synthetic member separation and family openings on the existing private path."""
from datetime import datetime, timedelta, UTC
from types import SimpleNamespace
import json

import pytest

from eva.application.conversation import ConversationTurn
from eva.bootstrap import family_life as family
from eva.contracts.canonical_json import canonical_json_bytes
from eva.adapters.model.private_contact import response_cue

NOW = datetime(2026, 12, 14, 14, tzinfo=UTC)


@pytest.fixture
def family_day(monkeypatch, tmp_path):
    board = {"contract": "EvaFamilyBoard/v1", "focus_items": [
        {"for_whom": "A", "label": "Toets Frans morgen"},
        {"for_whom": "B", "label": "Ontwerp brug"},
        {"for_whom": "Gezin", "label": "Samen koken"},
        {"for_whom": "A", "label": "Afgerond", "done": True}],
        "pinned_note": {"for_whom": "C", "text": "PRIVATE"},
        "groceries": [{"for_whom": "Gezin", "label": "PRIVATE"}]}
    (tmp_path / "family-board.json").write_text(json.dumps(board))
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"principal": "B", "binding": "bound", "interests": ["Project"],
       "openings": [{"from": "13:00", "until": "18:00", "topic": "Samen koken"}]}))
    monkeypatch.setenv("EVA_FAMILY_LIFE_FILE", str(path))
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    state = SimpleNamespace(guest=False, alias="telegram:1", delivery=None, sources=[], board=board, root=tmp_path)
    state.private_person_memory_sources = lambda p: SimpleNamespace(recent_private_exchanges=lambda **kw: ())
    state._private_followup_store = SimpleNamespace(delivered_contact=lambda owner, now:
        state.delivery if owner == "B" else None)
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: state.guest)
    monkeypatch.setattr(family, "_member", lambda r, p, n, turn=None: (tmp_path, p, p, state.alias, "bound"))
    monkeypatch.setattr(family, "private_initiative_day_context", lambda r, now: {
        "available": True, "sources": state.sources, "contract": "EvaPrivateDayContext/v1",
        "as_of": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "is_execution_permission": False})
    return state


def chat(person="B"):
    return ConversationTurn.private("tenant", "installation", person, "telegram:1", "reply",
                                    "Ja, doe maar", "2026-12-14T14:10:00Z")


def test_study_and_project_are_personal_and_untrusted(family_day):
    a = family.with_family_context(family_day, chat("A"), ())
    b = family.with_family_context(family_day, chat(), a)
    assert "Toets Frans" in a[0].text and "brug" not in a[0].text and "Project" not in a[0].text
    assert "Toets Frans" not in b[0].text and "brug" in b[0].text and "Project" in b[0].text
    for recent in a, b:
        assert "PRIVATE" not in str(recent) and "Afgerond" not in str(recent)
        assert "Samen koken" in str(recent)
        assert "schoolwerk" in response_cue("", recent, social=True)
    family_day.guest = True
    assert family.with_family_context(family_day, chat(), b) == ()


def test_one_live_opening_and_its_private_reply_survive_restart(family_day):
    state = family_day
    (ref, context), = family._read(state, "B", NOW)
    assert family._read(state, "A", NOW) == ()
    assert family._read(state, "B", NOW + timedelta(days=1))[0][0]["episode"] == ref["episode"]
    assert family._read(state, "B", NOW + timedelta(hours=5)) == ()
    state.delivery = NOW, "Zullen we pasta maken?", {"private_family_source": ref}
    assert family._read(state, "B", NOW) == ()
    recent = family.with_family_context(state, chat(), ())
    assert recent[-1].text == "Zullen we pasta maken?"
    assert "pasta" not in str(family.with_family_context(state, chat("A"), recent))
    state.alias = "telegram:2"
    assert "pasta" not in str(family.with_family_context(state, chat(), recent))


def test_changed_board_cancels_and_prompt_fits_even_with_long_records(family_day):
    state = family_day
    state.sources = [{"principal_id": "B", "document_id": str(i), "content_sha256": str(i),
        "occurred_at": "2026-12-14T11:00:00Z", "text": "a" * 510, "truncated": False,
        "source_ref": "x"*300} for i in range(3)]
    state.board["focus_items"].extend([{"for_whom": "B", "label": "🎶"*200}] * 5)
    path = state.root / "family-board.json"
    path.write_text(json.dumps(state.board))
    reader = family.FamilyMoments("B", lambda: state)
    reader.refresh(NOW)
    key, = reader.bindings(NOW)
    ctx = reader.context(key, NOW)
    assert ctx and len(canonical_json_bytes(ctx)) <= 4096
    assert len(key["sources"]) == len(ctx["sources"]) >= 1
    state.board["focus_items"][1]["done"] = True
    path.write_text(json.dumps(state.board))
    assert reader.context(key, NOW, live=True) is None

def test_first_morning_reads_only_the_speakers_own_yesterday(family_day, monkeypatch):
    from dataclasses import replace
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(hour=7)
    monkeypatch.setattr(family, "datetime", Clock)
    def personal(principal):
        doc = SimpleNamespace(occurred_at="2026-12-13T21:00:00Z", content="Oefenen " + principal)
        return SimpleNamespace(recent_private_exchanges=lambda **kw: ((doc, "day_context"),))
    family_day.private_person_memory_sources = personal
    morning = replace(chat("A"), text="Goedemorgen", occurred_at="2026-12-14T07:00:00Z")
    first = family.with_family_context(family_day, morning, ())
    assert "Oefenen A" in first[0].text and "Oefenen B" not in first[0].text
    second = family.with_family_context(family_day, morning, (
        family.RecentConversationMessage("Eva", "Hoi!", morning.occurred_at),))
    assert "Oefenen" not in second[0].text


def test_only_owner_sees_project_and_only_new_revision_reopens(family_day, monkeypatch):
    state = family_day
    path = state.root / "preferences.json"
    cfg = json.loads(path.read_bytes())
    cfg["project"] = {"name": "Fixture"}
    cfg["openings"].append({"topic": "Projectplan", "project": True, "from": "07:00", "until": "21:00"})
    path.write_text(json.dumps(cfg))
    state.revision = "A"
    state.older = [{"revision": "old", "subject": "Earlier"}]
    monkeypatch.setattr(family, "project_progress", lambda project, now:
        {"recent_local_commits": [{"subject": "Revision " + state.revision, "revision": state.revision},
                                  *state.older]} if project else None)
    a = family.with_family_context(state, chat("A"), ())
    b = family.with_family_context(state, chat("B"), ())
    assert "Revision" not in repr(a) and "Revision A" in repr(b)
    meal, project = family._read(state, "B", NOW)
    assert "Revision" not in repr(meal) and "Revision A" in repr(project)
    assert "Ontwerp brug" not in repr(project)
    assert project[0]["episode"] == family._read(state, "B", NOW+timedelta(days=1))[1][0]["episode"]
    state.older = []
    trimmed = family._read(state, "B", NOW)[1][0]
    assert project[0]["episode"] == trimmed["episode"] and project[0]["facts"] != trimmed["facts"]
    state.revision = "B"
    updated_meal, updated_project = family._read(state, "B", NOW)
    assert updated_meal == meal and updated_project[0]["episode"] != project[0]["episode"]
    assert family.FamilyMoments("B", lambda: state).context(project[0], NOW, live=True) is None


def test_project_progress_uses_only_two_local_subjects_on_selected_ref(tmp_path):
    import subprocess
    from eva.adapters.connectors.project_progress import project_progress
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)
    git("init", "-b", "selected")
    for title in ["first", "second", "third"]:
        git("-c", "user.name=Tester", "-c", "user.email=synthetic@example.test",
            "commit", "--allow-empty", "-m", title, "-m", "private body")
    git("switch", "-c", "other")
    git("-c", "user.name=Tester", "-c", "user.email=synthetic@example.test",
        "commit", "--allow-empty", "-m", "unrelated")
    now = datetime.now(UTC)
    source = {"name": "Fixture", "path": str(tmp_path), "branch": "selected"}
    data = project_progress(source, now)
    assert data and [item["subject"] for item in data["recent_local_commits"]] == ["third", "second"]
    assert "private" not in repr(data) and "Tester" not in repr(data) and "@" not in repr(data)
    assert project_progress(source, now + timedelta(days=15)) is None
    assert project_progress(dict(source, branch="--all"), now) is None
    assert project_progress(dict(source, branch="missing"), now) is None


def test_private_initiative_checks_both_sides_and_plans_before_contact(family_day, monkeypatch):
    from eva.adapters.model.private_conversation_followup import prepare_family_contact
    state = family_day
    state.sources = [{"principal_id": "B", "document_id": "one", "content_sha256": "a",
        "occurred_at": "2026-12-14T11:00:00Z", "text": "Ik eet later.", "truncated": False,
        "source_ref": "x", "evidence_ref": "y"}]
    reply = SimpleNamespace(text="Ik bewaar een portie.", text_sha256="b", generated_at="2026-12-14T11:01:00Z")
    monkeypatch.setattr(family, "private_day_exchange_reply", lambda *a, **kw: reply)
    path = state.root / "wall-dashboard-config.json"
    path.write_text(json.dumps({"members": [{"id": "p", "name": "B"}, {"id": "q", "name": "A"}],
        "custom_events": [{"member_id": "q", "date": "2026-12-14", "title": "PRIVATE"},
                          {"member_id": "p", "date": "2026-12-14", "title": "Avondles"}]}))
    reader = family.FamilyMoments("B", lambda: state)
    reader.refresh(NOW)
    key, = reader.bindings(NOW)
    assert "portie" not in repr(key) and "Avondles" not in repr(key)
    body = {}
    prepare_family_contact(body, "Eva", "", reader.context(key, NOW))
    assert "Avondles" in repr(body) and "PRIVATE" not in repr(body)
    assert "portie" in repr(body) and "Ik eet later" in repr(body)
    assert "2026-12-14T17:00:00Z" in repr(body)
    state.delivery = NOW, "Reken op mij.", {"private_family_source": key}
    assert "Reken op mij" in str(family.with_family_context(state, chat(), ()))
    reply.text_sha256 = "corrected"
    assert "Reken op mij" not in str(family.with_family_context(state, chat(), ()))
    state.delivery = None
    assert reader.context(key, NOW, live=True) is None
    reply.text_sha256 = "b"
    path.unlink()
    assert reader.context(key, NOW, live=True) is None
    reply.generated_at = "2026-12-14T13:59:00Z"
    assert not family._read(state, "B", NOW)


def test_feedback_survives_other_conversations_but_dismissal_is_not_a_topic_ban(family_day):
    state = family_day
    (prior, _), = family._read(state, "B", NOW)
    state.sources = [{"principal_id": "B", "document_id": "later", "content_sha256": "a",
        "occurred_at": "2026-12-14T11:00:00Z", "text": "Ander gesprek.", "truncated": False}]
    state.kind = "dismiss"
    state._private_followup_store.family_responses = lambda *a, **kw: {
        prior["topic_binding"]: (NOW - timedelta(hours=4), state.kind, prior, "checked")}
    assert not family._read(state, "B", NOW)
    state.board["focus_items"][1]["done"] = True
    (state.root / "family-board.json").write_text(json.dumps(state.board))
    assert family._read(state, "B", NOW)
    state.kind = "mute"
    prefs = state.root / "preferences.json"
    cfg = json.loads(prefs.read_bytes())
    cfg["openings"][0]["until"] = "19:00"
    prefs.write_text(json.dumps(cfg))
    assert not family._read(state, "B", NOW)
    state.kind = "resume"
    assert family._read(state, "B", NOW)


def test_later_forbids_immediate_contact_and_has_a_stable_review(family_day):
    from eva.adapters.model.private_conversation_followup import allowed_followup, prepare_family_contact
    state = family_day
    (prior, _), = family._read(state, "B", NOW)
    state._private_followup_store.family_responses = lambda *a, **kw: {
        prior["topic_binding"]: (NOW - timedelta(hours=1), "later", prior, "checked")}
    (key, ctx), = family._read(state, "B", NOW)
    body = {}
    prepare_family_contact(body, "Eva", "", ctx)
    assert "uitsluitend silence" in body["instructions"]
    assert key["episode"] != prior["episode"]
    assert family._read(state, "B", NOW+timedelta(minutes=1))[0][0] == key
    values = {"disposition": "respond", "urgency": 1, "expression": "Nu?"}
    assert not allowed_followup(values, True, context=ctx)
    assert allowed_followup(values, True, context=ctx, revisit=True)
    choice = {"disposition": "silence", "urgency": 0, "expression": None,
        "next_attention": {"at": "2026-12-14T15:00:00Z", "reason": "Later", "source_event_id": None}}
    assert allowed_followup(choice, True, context=ctx)
    assert not allowed_followup(choice, True, context=ctx, revisit=True)

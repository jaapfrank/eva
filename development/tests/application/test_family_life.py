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

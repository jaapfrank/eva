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
    monkeypatch.setattr(family, "private_initiative_day_context", lambda r, now, through=None: {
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

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(family, "datetime", Clock)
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


def test_meal_after_other_chats_rechecks_private_statement_and_reply(family_day, monkeypatch):
    from dataclasses import replace
    state = family_day
    path = state.root / "preferences.json"
    cfg = json.loads(path.read_bytes())
    cfg["openings"][0]["terms"] = ["eten", "eet"]
    path.write_text(json.dumps(cfg))
    state.sources = [{"principal_id": "B", "document_id": str(i), "content_sha256": str(i),
        "occurred_at": f"2026-12-14T1{3-i}:00:00Z", "text": "Ander onderwerp", "truncated": False,
        "source_ref": str(i), "evidence_ref": "reply"} for i in range(3)]
    meal = dict(state.sources[-1], text="Ik eet alleen", document_id="4",
                occurred_at="2026-12-14T08:00:00Z", content_sha256="meal")
    matched = [meal]
    reply = SimpleNamespace(text="Dan voor één", generated_at="2026-12-14T08:01:00Z", text_sha256="original")

    def read(r, now, terms=(), principal=None, through=None):
        if terms:
            assert terms == ("eten", "eet") and principal == "B"
        return {"available": True, "sources": matched if terms else state.sources,
                "is_execution_permission": False}

    monkeypatch.setattr(family, "private_initiative_day_context", read)
    monkeypatch.setattr(family, "private_day_exchange_reply",
                        lambda r, item, now: reply if item == meal else None)
    reader = family.FamilyMoments("B", lambda: state)
    reader.refresh(NOW)
    key, = reader.bindings(NOW)
    ctx = reader.context(key, NOW, live=True)
    assert ctx and not ctx["is_execution_permission"]
    assert [s["document_id"] for s in ctx["sources"]] == ["0", "1", "4"]
    assert ctx["sources"][-1]["reply_text"] == reply.text and "alleen" not in str(key)
    state.delivery = NOW, "Pasta?", {"private_family_source": key}
    assert "Pasta?" in str(family.with_family_context(state, chat(), ()))
    question = replace(chat(), text="Wat eten we?")
    assert "Ik eet alleen" in str(family.with_family_context(state, question, ()))
    assert "Ik eet alleen" not in str(family.with_family_context(state, replace(chat("A"), text=question.text), ()))
    assert "Ik eet alleen" not in str(family.with_family_context(state, chat(), ()))
    reply.text_sha256 = "edited"
    assert "Pasta?" not in str(family.with_family_context(state, chat(), ()))
    state.delivery = None
    assert reader.context(key, NOW, live=True) is None
    reply.text_sha256 = "original"
    matched[:] = [dict(meal, text="We eten samen", content_sha256="corrected")]
    assert "We eten samen" in str(family.with_family_context(state, question, ()))
    assert reader.context(key, NOW, live=True) is None
    matched.clear()
    assert reader.context(key, NOW, live=True) is None
    assert "Ik eet alleen" not in str(family.with_family_context(state, question, ()))


def test_morning_topic_shares_three_source_budget(family_day, monkeypatch):
    from dataclasses import replace
    state = family_day
    path = state.root / "preferences.json"
    cfg = json.loads(path.read_bytes())
    cfg["openings"][0]["terms"] = ["eten"]
    path.write_text(json.dumps(cfg))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(hour=7)

    monkeypatch.setattr(family, "datetime", Clock)
    docs = [SimpleNamespace(document_id=str(n), occurred_at=f"2026-12-13T{21-n}:00:00Z",
                           content=f"Bron {n}") for n in range(4)]
    state.private_person_memory_sources = lambda p: SimpleNamespace(
        recent_private_exchanges=lambda **kw: [(d, None) for d in docs[:3]])
    question = replace(chat(), text="Wat eten we?", occurred_at="2026-12-14T07:00:00Z")
    for doc in (docs[0], docs[-1]):
        match = dict(text=doc.content, truncated=False, occurred_at=doc.occurred_at, document_id=doc.document_id)
        monkeypatch.setattr(family, "_related", lambda *args: match)
        text = family.with_family_context(state, question, ())[0].text
        assert text.count(doc.content) == 1 and text.count("Bron ") == 3
    monkeypatch.setattr(family, "_related", lambda *args: None)
    docs[0].content = "Ik eet mee " * 60 + "Toch niet"
    assert "Ik eet mee" not in family.with_family_context(state, question, ())[0].text
    state.sources = [dict(match, principal_id="B", content_sha256="long",
                          truncated=True, text=docs[0].content[:512])]
    monkeypatch.setattr(family, "private_day_exchange_reply", lambda *args, **kw: None)
    (_, ctx), = family._read(state, "B", NOW)
    assert ctx["sources"][0]["truncated"] and "Ik eet mee" not in str(ctx)


def test_later_keeps_valid_older_topic_after_other_chats(family_day, monkeypatch):
    state = family_day
    path = state.root / "preferences.json"
    cfg = json.loads(path.read_bytes())
    cfg["openings"][0].update(terms=["eten"], needs_exchange=True)
    path.write_text(json.dumps(cfg))
    state.sources = [{"principal_id": "B", "document_id": str(i), "content_sha256": str(i),
        "occurred_at": f"2026-12-13T{21-i}:00:00Z", "text": "Bron", "truncated": False} for i in range(3)]
    meal = dict(state.sources[-1], text="Eten", document_id="4", occurred_at="2026-12-13T18:00:00Z")
    monkeypatch.setattr(family, "_related", lambda *args: meal)
    monkeypatch.setattr(family, "private_day_exchange_reply", lambda *args, **kw: None)
    (key, _), = family._read(state, "B", NOW)
    state._private_followup_store.family_responses = lambda owner, alias, topics, now: {
        topics[0]: (NOW, "later", key, "a"*64)}
    state.sources = [dict(state.sources[0], document_id="later", text="later",
                          occurred_at="2026-12-14T11:00:00Z"), *state.sources[:2]]
    (followup, _), = family._read(state, "B", NOW)
    assert followup["deferred"] and followup["sources"] != key["sources"]
    assert followup["sources"][-1] == key["sources"][-1]
    monkeypatch.setattr(family, "_related", lambda *args: None)
    assert not family._read(state, "B", NOW)


def test_delivered_project_context_survives_new_commits_but_not_removed_history(family_day, monkeypatch):
    import subprocess
    from dataclasses import replace
    state = family_day
    repo = state.root / "fixture"
    repo.mkdir()
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-14T06:00:00Z")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-12-14T06:00:00Z")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(family, "datetime", Clock)

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Tester",
                               "-c", "user.email=synthetic@example.test", *args],
                              check=True, capture_output=True)

    def commit(title):
        git("commit", "--allow-empty", "-m", title, "-m", "unshared body")

    git("init", "-b", "selected")
    commit("Earlier title")
    commit("Original title")
    path = state.root / "preferences.json"
    cfg = json.loads(path.read_bytes())
    cfg["project"] = {"name": "Fixture", "branch": "selected", "path": str(repo)}
    cfg["openings"][0]["project"] = True
    path.write_text(json.dumps(cfg))
    (key, _), = family._read(state, "B", NOW)
    question = replace(chat(), text="Vertel eens verder.")
    state.delivery = NOW, "Idee voor de brug", {"private_family_source": key}
    assert "Idee voor de brug" in str(family.with_family_context(state, question, ()))
    for title in ("New title", "Current title"):
        commit(title)
        context = str(family.with_family_context(state, question, ()))
        assert "Idee voor de brug" in context and title in context
        assert "Earlier title" not in context and "unshared body" not in context
        assert not family._read(state, "B", NOW)
    assert "Original title" not in context
    assert "Idee voor de brug" not in str(family.with_family_context(state, chat("A"), ()))
    assert not family.project_progress(cfg["project"], NOW, historical="--all")
    assert not family.project_progress(cfg["project"], NOW + timedelta(days=15), historical=key["revision"])
    old = state.delivery
    state.delivery = None
    assert family.FamilyMoments("B", lambda: state).context(key, NOW, live=True) is None
    state.delivery = old
    cfg["interests"] = ["Changed"]
    path.write_text(json.dumps(cfg))
    assert "Idee voor de brug" not in str(family.with_family_context(state, question, ()))
    cfg["interests"] = ["Project"]
    path.write_text(json.dumps(cfg))
    git("branch", "same-history")
    cfg["project"]["branch"] = "same-history"
    path.write_text(json.dumps(cfg))
    assert "Idee voor de brug" not in str(family.with_family_context(state, question, ()))
    cfg["project"]["branch"] = "selected"
    path.write_text(json.dumps(cfg))
    assert "Idee voor de brug" in str(family.with_family_context(state, question, ()))
    git("switch", "--orphan", "new-root")
    commit("Independent work")
    git("branch", "-f", "selected", "new-root")
    assert "Idee voor de brug" not in str(family.with_family_context(state, question, ()))


@pytest.mark.parametrize("kind", ["private_family_source", "private_exchange_source"])
def test_acceptance_rechecks_original_sources_after_new_messages(family_day, monkeypatch, kind):
    from eva.bootstrap.private_continuity import private_initiative_day_context

    state = family_day
    docs = [SimpleNamespace(document_id=str(i), principal_id="B", source_ref=f"source:{i}",
        evidence_ref=f"reply:{i}", occurred_at=f"2026-12-14T1{3-i}:00:00Z", content=f"Keuze {i}")
        for i in range(3)]
    selections = []

    def read(*, now, limit, through=None):
        selections.append((now, through))
        return [(doc, "day_context") for doc in docs
                if family.parse_utc_timestamp(doc.occurred_at) <= (through or now)][:limit]

    state._owner_memory_sources = lambda: SimpleNamespace(recent_private_exchanges=read)
    monkeypatch.setattr(family, "private_initiative_day_context", private_initiative_day_context)
    reply = SimpleNamespace(text="Pasta?", generated_at="2026-12-14T11:05:00Z", text_sha256="ab" * 32)
    monkeypatch.setattr(family, "private_day_exchange_reply",
                        lambda r, item, now: reply if item["document_id"] == "2" else None)
    (ref, _), = family._read(state, "B", NOW)
    assert len(ref["sources"]) == 3 and ref["answers"][-1]
    receipt = ref if kind == "private_family_source" else {"source_sha256": ref["answers"][-1]}
    state.delivery = NOW, "Pasta maken?", {kind: receipt}
    docs.insert(0, SimpleNamespace(**{**vars(docs[0]), "document_id": "later",
                                    "occurred_at": "2026-12-14T14:01:00Z"}))
    now = NOW + timedelta(minutes=10)
    member = family._member(state, "B", now)
    facts, openings = family._facts(member, now)

    def prior():
        return family._previous(state, member, now, chat(), facts, openings)

    previous = prior()
    assert previous is not None and previous.text == "Pasta maken?"
    assert selections == [(NOW, None), (now, NOW)]
    reply.text_sha256 = "cd" * 32
    assert prior() is None
    reply.text_sha256 = "ab" * 32
    docs[-1].content = "Nieuwe keuze"
    assert prior() is None
    docs.pop()
    assert prior() is None


def planning_profile(state):
    config = state.root / "preferences.json"
    cfg = json.loads(config.read_bytes())
    cfg["openings"] = [{"from": "07:30", "until": "22:30", "topic": "Samen voorbereiden", "needs_plan": True}]
    config.write_text(json.dumps(cfg))


def test_prepare_useful_plan_from_current_shared_work_only(family_day):
    from eva.adapters.model.private_conversation_followup import allowed_followup, prepare_family_contact
    state = family_day
    planning_profile(state)
    reader = family.FamilyMoments("B", lambda: state)
    reader.refresh(NOW)
    key, = reader.bindings(NOW)
    ctx = reader.context(key, NOW)
    body = {}
    prepare_family_contact(body, "Eva", "", ctx)
    assert "Werk één nuttig stukje" in body["instructions"]
    assert isinstance(ctx, dict)
    postponed = {**ctx, "family_moment": dict(ctx["family_moment"], asked_later=True)}
    second = {}
    prepare_family_contact(second, "Eva", "", postponed, revisit=True)
    assert "Herhaal het voorstel" in second["instructions"]
    assert "Werk één nuttig stukje" not in second["instructions"]
    assert "Gebruik null voor next_attention" in second["instructions"]
    assert "Ontwerp brug" in str(body["input"]) and "Samen koken" in str(body["input"])
    assert "PRIVATE" not in str(body) and "Frans" not in str(body)
    assert not allowed_followup(dict(disposition="respond", expression="OK", urgency=1, initiative={"run":True}),
                                True, context=ctx)
    state.sources = [dict(principal_id="B", document_id="other", content_sha256="hash",
        occurred_at="2026-12-14T11:00:00Z", text="Andere vraag", truncated=False)]
    assert family._read(state, "B", NOW)[0][0]["episode"] == key["episode"]
    assert reader.context(key, NOW, live=True) is None
    state.sources = []
    for item in state.board["focus_items"]:
        if item["for_whom"] in ("Gezin", "B"):
            item["done"] = True
    state.board["pinned_note"] = {"for_whom":"Gezin", "text":"Oude notitie"}
    (state.root/"family-board.json").write_text(json.dumps(state.board))
    assert not family._read(state, "B", NOW)
    assert reader.context(key, NOW, live=True) is None


def test_upcoming_board_date_triggers_preparation_then_disappears(family_day):
    state = family_day
    planning_profile(state)
    (state.root/"family-board.json").unlink()
    assert not family._read(state, "B", NOW)
    event = {"member_id": "gezin", "date": "2026-12-15", "start_time": "17:15", "title": "Training"}
    path = state.root / "wall-dashboard-config.json"
    path.write_text(json.dumps({"custom_events":[event, dict(event, member_id="x", title="PRIVATE")]}))
    (key, ctx), = family._read(state, "B", NOW)
    assert "Training" in str(ctx) and "PRIVATE" not in str(ctx)
    assert key["episode"] == family._read(state, "B", NOW+timedelta(days=1))[0][0]["episode"]
    assert not family._read(state, "B", NOW+timedelta(days=2))
    path.write_text(json.dumps({"custom_events":[dict(event, start_time="17:45")]}))
    assert key["episode"] != family._read(state, "B", NOW)[0][0]["episode"]


def test_plan_ignores_expired_dates_before_limiting_and_does_not_depend_on_pinned_note(family_day):
    state = family_day
    planning_profile(state)
    old = {"date":"2026-12-14","time":"","start_time":"09:00","title":"Afgelopen","member_id":"gezin"}
    path = state.root / "wall-dashboard-config.json"
    path.write_text(json.dumps({"custom_events":[old]*5+[dict(old, start_time="16:00", title="Straks")]}))
    (key, ctx), = family._read(state, "B", NOW)
    assert "Straks" in str(ctx) and "Afgelopen" not in str(ctx)
    state.board["pinned_note"] = {"for_whom":"Gezin", "text":"Losse notitie"}
    (state.root/"family-board.json").write_text(json.dumps(state.board))
    assert family._read(state, "B", NOW)[0][0] == key
    opts = json.loads((state.root / "preferences.json").read_bytes())["openings"]
    member = family._member(state, "B", NOW)
    facts, _ = family._facts(member, NOW)
    assert family._delivered_facts_match(member, opts[0], facts, key, NOW, NOW)

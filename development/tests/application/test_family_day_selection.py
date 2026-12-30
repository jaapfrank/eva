"""Synthetic daily context, scoped to one current person and project selection."""
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace as Record

from eva.adapters.postgres.private_postponement import delivery_key
from eva.application.task_runtime import engine
from eva.bootstrap import family_life, family_projects, personal_day
from tests.application.test_family_life import NOW, chat, family_day as family_day


def test_project_catalog_validated_once_per_turn_and_never_reused(family_day, monkeypatch):
    state = family_day
    path = state.root / "preferences.json"
    cfg = json.loads(path.read_text())
    project = dict(project_id="atlas", name="Atlas", path="/synthetic", branch="main")
    cfg["projects"] = [project]
    cfg["openings"].append(dict(cfg["openings"][0], project=True, project_id="atlas"))
    path.write_text(json.dumps(cfg))
    checks = []
    calls = []
    validate = family_projects.valid_branch
    monkeypatch.setattr(family_projects, "valid_branch", lambda b: checks.append(b) or validate(b))
    monkeypatch.setattr(family_life, "project_progress", lambda p, at: calls.append(p["project_id"]))
    monkeypatch.setattr("eva.bootstrap.project_commitment.project_commitment", lambda *args: None)
    turn = replace(chat(), text="Hoe gaat het met Atlas?")
    context = family_life.with_family_context(state, turn, ())
    assert json.loads(context[0].text)["projects"][0]["project_id"] == "atlas"
    assert checks == ["main"] and calls == ["atlas"]
    cfg["projects"].append({"project_id": "atlas"})
    path.write_text(json.dumps(cfg))
    context = family_life.with_family_context(state, turn, ())
    assert "projects" not in json.loads(context[0].text) and calls == ["atlas"]


def test_first_topic_respects_selected_project_and_exact_folded_words():
    family = {"terms": ["café"]}
    project = dict(family, project=True, project_id="atlas")
    choose = engine().household_turn_topic
    assert choose("CAFÉ!", [project, family], set(), None) is family
    assert choose("CAFÉ!", [project, family], {"atlas"}, None) is project
    assert choose("cafés", [project, family], {"atlas"}, None) is None


def test_reminders_are_bounded_stable_and_receipt_rechecks_audience_and_time():
    before = NOW - timedelta(minutes=2)
    token = "synthetic"
    key = delivery_key(token, "7", timer=True, requested=True)

    def reminder(minutes, name, **updates):
        row = dict(principal_id="B", tenant_id="t", installation_id="i", execution_mode="deterministic",
                   created_at=before, trigger_kind="one_shot", status="active", last_fired_at=None,
                   fire_at=NOW + timedelta(minutes=minutes), action_payload={}, name=name, match_config={})
        return Record(**{**row, **updates})

    delivered = reminder(0, "delivered", status="completed", last_fired_at=before,
                         match_config={"_fires": [{"token": token, "state": "delivered"}]})
    rows = [reminder(45, "late"), reminder(5, "a"), reminder(5, "b"), reminder(3, "first"),
            reminder(5, "c"), reminder(5, "d"), reminder(1, "other", principal_id="A"),
            reminder(2, "future", created_at=NOW), reminder(1, "wrong", execution_mode="model"),
            reminder(0, "now"), delivered]

    def note(**updates):
        row = dict(principal_id="B", tenant_id="t", installation_id="i", notification_id=key,
                   channel="telegram", outcome="pending", created_at=before, title="Bad", body="Bad")
        return Record(**{**row, **updates})

    notes = [note(principal_id="A"), note(tenant_id="wrong"), note(installation_id="wrong"),
             note(channel="wall"), note(created_at=NOW), note(created_at=NOW-timedelta(hours=5)),
             note(notification_id=delivery_key(token, "8")),
             note(created_at=NOW-timedelta(hours=4), title="Correct", body="Correct")]
    feedback = Record(list_recent=lambda *, principal_id, limit: notes[:limit])
    runtime = Record(heartbeat=Record(store=Record(list_triggers=lambda **kw: iter(rows)), private_feedback=feedback))
    member = (None, "B", "B", "telegram:7", "bound")
    turn = replace(chat(), occurred_at=before.strftime("%Y-%m-%dT%H:%M:%SZ"))
    facts = {}
    receipt, = personal_day.add_personal_day(runtime, member, turn, (), facts, NOW)
    assert receipt.text == "Correct"
    assert [r["text"] for r in facts["planned_reminders"]] == ["first", "a", "b", "c"]
    delivered.principal_id = "A"
    reads = []
    feedback.list_recent = lambda **kw: reads.append(kw) or notes
    assert personal_day.add_personal_day(runtime, member, turn, (), {}, NOW) == ()
    assert not reads


def test_unbound_delivery_skips_private_history_and_muted_plan_skips_agenda(family_day, monkeypatch):
    state = family_day
    store = state._private_followup_store
    member = family_life._member(state, "B", NOW)
    with monkeypatch.context() as patch:
        state.delivery = NOW, "old", {"private_family_source": {"scope": "stale"}}
        reads = []
        patch.setattr(family_life, "private_initiative_day_context", lambda *a, **kw: reads.append(kw) or {})
        assert family_life._previous(state, member, NOW, chat(), {}, []) is None
        assert not reads
    state.delivery = None
    path = state.root / "preferences.json"
    cfg = json.loads(path.read_text())
    cfg["openings"][0]["needs_plan"] = True
    path.write_text(json.dumps(cfg))
    store.family_responses = lambda owner, alias, topics, now: {topics[0]: (now, "mute", None, None)}
    monkeypatch.setattr(family_life, "plan_facts", lambda *args: reads.append(args) or {})
    assert family_life._read(state, "B", NOW) == ()
    assert not reads

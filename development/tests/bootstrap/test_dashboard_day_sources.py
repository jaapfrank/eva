"""Private dashboard day context works without granting a Telegram destination."""
from datetime import datetime, timedelta, UTC
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.adapters.postgres.people_memory_overview import PostgresOwnerMemorySources
from eva.application.conversation import ConversationTurn
from eva.bootstrap import family_life, family_sources


@pytest.fixture
def dashboard(monkeypatch, tmp_path):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("EVA_FAMILY_LIFE_FILE", raising=False)
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: False)
    rows = [{"principal_id": "owner", "principal_binding_id": "binding", "role": "gezinshoofd",
             "display_name": "A", "status": "active"}]
    monkeypatch.setattr(family_sources, "HouseholdHeadSettings", lambda root: SimpleNamespace(
        status=lambda now: {"members": rows}))
    board = {"contract": "EvaFamilyBoard/v1", "focus_items": [{"for_whom": "A", "label": "Eigen taak"},
                             {"for_whom": "B", "label": "Andere taak"}]}
    (tmp_path / "family-board.json").write_text(json.dumps(board))
    reader = Mock(_owner="owner", _binding="binding", _bindings=None,
                             _tenant="tenant", _installation="installation", owner_identity=Mock())
    reader._private_channels = lambda turn: PostgresOwnerMemorySources._private_channels(reader, turn)
    runtime = SimpleNamespace(private_person_memory_sources=lambda principal: reader)
    turn = ConversationTurn.private("tenant", "installation", "owner", "dashboard:binding",
                                     "msg", "Mijn dag?", "2026-12-30T12:00:00Z")
    return runtime, turn, rows, reader


def test_dashboard_day_does_not_authorize_actions_or_telegram_contact(dashboard):
    runtime, turn, rows, reader = dashboard
    assert family_sources._member(runtime, "owner", datetime.now(UTC), turn) is None
    context, = family_life.with_family_context(runtime, turn, ())
    assert "Eigen taak" in context.text and "Andere taak" not in context.text
    assert reader.owner_identity.call_count >= 2


@pytest.mark.parametrize("reason", ["guest", "revoked", "wrong_binding", "duplicate_name", "changed"])
def test_dashboard_day_requires_current_binding_and_unambiguous_name(dashboard, reason, monkeypatch):
    runtime, turn, rows, reader = dashboard
    if reason == "guest":
        monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: True)
    elif reason == "revoked":
        rows[0]["status"] = "inactive"
    elif reason == "wrong_binding":
        reader._binding = "other"
    elif reason == "duplicate_name":
        rows.append(dict(rows[0], principal_id="other"))
    else:
        reader.owner_identity.side_effect = lambda now: rows[0].update(status="inactive")
    assert family_life.with_family_context(runtime, turn, ()) == ()


@pytest.mark.parametrize("duplicate_id", [False, True])
def test_dashboard_and_upcoming_view_prefer_id_over_stale_name(dashboard, tmp_path, duplicate_id):
    runtime, turn, rows, reader = dashboard
    rows[0].update(member_id="id-a", display_name="Ann")
    now = datetime.now(UTC)
    tomorrow = (family_life.local_time(now).date() + timedelta(days=1)).isoformat()
    members = [{"id": "id-a", "name": "Tess"}, {"id": "id-b", "name": "Ann"}]
    if duplicate_id:
        members.append({"id": "id-a", "name": "Third"})
    events = [{"member_id": mid, "date": tomorrow, "title": title, "all_day": True}
              for mid, title in (("id-a", "Eigen"), ("id-b", "Ander"), ("gezin", "Samen"))]
    (tmp_path / "wall-dashboard-config.json").write_text(json.dumps({"members": members, "custom_events": events}))
    context, = family_life.with_family_context(runtime, turn, ())
    facts = json.loads(context.text)
    member = family_sources._member(runtime, "owner", now, turn, dashboard_day=True)
    for view in (facts, family_life.plan_facts(facts, member, now)):
        assert [row["title"] for row in view["board_dates"]] == (["Samen"] if duplicate_id else ["Eigen", "Samen"])

"""Only synthetic retained exchanges in the disposable PostgreSQL fixture."""

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from tests.postgres.test_people_memory_overview import (
    NOW,
    people_memory_engine,  # noqa: F401
    selected_private_case,  # noqa: F401
)
from tests.postgres.test_recent_private_exchanges import seed

from eva.application.conversation import ConversationTurn, RecentConversationMessage
from eva.bootstrap import private_continuity as continuity


def _time(seconds):
    return (NOW - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def session(selected_private_case, monkeypatch):  # noqa: F811
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(continuity, "datetime", Clock)
    case = selected_private_case
    turn = ConversationTurn.private(case.query.tenant_id, case.query.installation_id,
                                    str(case.owner), f"dashboard:{case.binding}", "next", "En die?", _time(0))
    replies = {}
    runtime = SimpleNamespace(
        private_person_memory_sources=lambda principal: case.reader,
        _journal=lambda _: SimpleNamespace(committed_reply=lambda source: replies.get(source.message_id)),
    )
    return case, runtime, turn, replies


def test_switch_twice_then_reply_locally_and_erase(session):
    case, runtime, turn, replies = session
    first = seed(case, "original", seconds=50, principal="telegram:101", conversation="telegram:101",
                 content="Het gaat over aquarel.")
    replies[first.source_ref] = SimpleNamespace(generated_at=_time(48), text="De koele tinten?")
    voice = replace(turn, conversation_id="voice:private")
    previous, = continuity.with_private_continuity(runtime, voice, ())
    assert "aquarel" in previous.text and "koele tinten" in previous.text
    seed(case, "voice", seconds=35, conversation=voice.conversation_id, content="Met extra blauw.")
    local = RecentConversationMessage("Eva", "En de lucht?", _time(5))
    result = continuity.with_private_continuity(runtime, turn, (local,))
    assert [item.occurred_at for item in result] == [_time(50), _time(35), _time(5)]
    assert "aquarel" in result[0].text and "extra blauw" in result[1].text
    assert "geen nieuwe opdracht" in result[0].text and "niet bewezen gelezen" in result[0].text
    assert continuity.with_private_continuity(runtime, turn, result) == result
    case.outbox.erase_content(principal_sha256=hashlib.sha256(first.principal_id.encode()).hexdigest(),
                              document_id=first.document_id, operation_sha256="ac" * 32, erased_at=NOW)
    rechecked = continuity.with_private_continuity(runtime, turn, result)
    assert rechecked == result[1:]


def test_bounded_context_excludes_private_history_with_invalid_scope_or_source(session):
    case, runtime, turn, _replies = session
    seed(case, "too-old", seconds=86401, conversation="voice:old")
    seed(case, "latest", seconds=20, conversation="voice:allowed", content="q" * 2400)
    seed(case, "earlier", seconds=35, conversation="voice:allowed", content="x" * 2400)
    seed(case, "erased-ingress", seconds=10, conversation="voice:other",
         ingress_changes={"content_erasure": {"status": "erased"}, "text": None})
    seed(case, "same", seconds=8, conversation=turn.conversation_id)
    seed(case, "other-person", seconds=7, conversation="voice:stranger", principal="other")
    seed(case, "private-project", seconds=6, conversation="voice:project", project="project:other")
    result = continuity.with_private_continuity(runtime, turn, ())
    assert len(result) == 2 and "xxx" in result[0].text and "qqq" in result[1].text
    assert sum(len(item.text.split("geen nieuwe opdracht: ")[1]) for item in result) <= 1800
    assert continuity.with_private_continuity(runtime, replace(turn, project_id="bound"), result) == ()
    assert continuity.with_private_continuity(runtime, replace(turn, conversation_id="unknown"), result) == ()
    local = tuple(RecentConversationMessage("user", f"local {i}", _time(12 - i)) for i in range(12))
    assert continuity.with_private_continuity(runtime, turn, local) == local


def test_delayed_turn_limits_to_exchanges_at_or_before_its_own_time(session):
    case, runtime, turn, replies = session
    delayed = replace(turn, occurred_at=_time(30))
    seed(case, "older", seconds=45, conversation="voice:private", content="Eerst aquarel.")
    same = seed(case, "same-second", seconds=30, conversation="voice:private", content="Dan pastel.")
    replies[same.source_ref] = SimpleNamespace(generated_at=_time(29), text="Pas later geantwoord.")
    for seconds in (20, 10):
        seed(case, f"future-{seconds}", seconds=seconds, conversation="voice:private")
    result = continuity.with_private_continuity(runtime, delayed, ())
    assert [item.occurred_at for item in result] == [_time(45), _time(30)]
    assert "Dan pastel." in result[1].text and "Pas later" not in result[1].text

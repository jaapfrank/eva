"""Resolve requests from synthetic, per-turn index snapshots. No real accounts or processes."""
from __future__ import annotations

import re
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from eva.adapters.connectors.codex_catalog import Catalog, Session
from eva.application.conversation import (
    ConversationActionCall,
    ConversationConflict,
    ConversationMediaContext,
    ConversationObservationBinding,
    ConversationReplyContext,
    ConversationTurn,
)
from eva.application.voice_context import VoiceContext, voice_context
from eva.bootstrap import codex_work
from eva.bootstrap.codex_projects import candidates, direct, execution_text, task_for
from eva.bootstrap.codex_work import FIND, CodexSessionActions, codex_scope
from eva.contracts.delegated_digital_work import CODEX_SESSION

OWNER, BINDING = str(uuid4()), str(uuid4())
DASHBOARD = "dashboard:" + BINDING
TEXT = "Ga in Codex verder met Sketch."
CHAT = "telegram:123"


def turn(text=TEXT, *, owner=OWNER, channel=DASHBOARD):
    return ConversationTurn.private("tenant", "installation", owner, channel,
                                    channel + ":44", text, "2026-01-01T10:00:00Z")


def session(folder="Sketch", title="Teken de tuin", *, project=None):
    return Session(str(uuid4()), rf"C:\SyntheticPrivate\{folder}", title,
                   str(uuid4()) if project else None, project)


def selected(message, *sessions):
    _, choices = candidates(message, Catalog(sessions, truncated=False))
    return {entry.thread_id for entry in choices.values()}


@pytest.mark.parametrize("target", ["Prentenkabinet", "Tekening", "Kies de kleuren"])
def test_new_project_is_found_by_current_name_folder_or_title(target):
    request = turn(f"Ga in Codex verder met {target}.")
    old = session()
    assert not selected(request, old)
    added = session("Tekening", "Kies de kleuren", project="Prentenkabinet")
    rows, choices = candidates(request, Catalog((old, added), False))
    assert rows[0]["project"] == "Prentenkabinet"
    assert rows[0]["title"] == "Kies de kleuren" and rows[0]["folder"] == "Tekening"
    assert list(choices) == [rows[0]["ref"]]
    binding, = choices.values()
    assert binding.thread_id == added.thread_id and binding.cwd == added.cwd
    assert "SyntheticPrivate" not in repr(rows) and added.thread_id not in repr(rows)
    assert added.project_id is not None and added.project_id not in repr(rows)
    assert execution_text(request) == request.text
    assert not selected(request, old)


def test_same_project_requires_a_title_or_a_freshly_resolved_reference():
    first = session()
    second = session(title="Teken het terras")
    shared = turn()
    rows, choices = candidates(shared, Catalog((first, second), False))
    assert not choices and len(rows) == 2
    assert not selected(shared, second, first)
    assert selected(turn("Hervat de Codexsessie van Sketch Teken het terras."), first, second) == {second.thread_id}
    ref, = (r["ref"] for r in rows if r["title"] == second.title)
    request = turn(f"Ga in Codex verder met {ref}.")
    assert selected(request, second, first) == {second.thread_id}
    assert not selected(request, first)
    assert not selected(request, replace(second, cwd=r"C:\SyntheticPrivate\Renamed"))
    assert not selected(request, replace(second, thread_id=str(uuid4())))
    assert not selected(request, replace(second, project_id=str(uuid4())))
    assert not selected(turn(request.text, owner=str(uuid4())), second)


def test_conflicting_titles_or_project_names_cannot_be_chosen_by_order():
    first = session("Art", "Kleuren", project="Palet")
    second = session("Draw", "Kleuren", project="Palet")
    for name in ("Kleuren", "Palet"):
        query = turn(f"Ga in Codex verder met {name}.")
        assert not selected(query, first, second)
        assert not selected(query, second, first)


def test_shorter_name_inside_a_longer_one_never_adds_an_extra_project():
    short = session("Ink", "Pen")
    long = session("Ink Pro", "Penseel")
    assert short.thread_id not in selected(turn("Ga in Codex verder met Ink Pro."), short, long)
    assert not selected(turn("Ga in Codex verder met Inkpot."), short, long)


def test_parallel_selection_requires_distinct_explicit_targets_and_separate_directories():
    labels = ("Sketch", "Eiland", "Water", "Zeilen", "Haven", "Toren", "Vissers")
    sessions = tuple(session(name, f"Ontwerp nummer {i}") for i, name in enumerate(labels))
    for count in (1, 3, 6):
        request = turn("Ga in Codex verder met " + " en ".join(labels[:count]) + ".")
        assert selected(request, *sessions) == {row.thread_id for row in sessions[:count]}
    assert not selected(turn("Ga in Codex verder met " + " en ".join(labels) + "."), *sessions)
    assert not selected(turn("Ga in Codex verder met Ontwerp nummer 0 en Ontwerp nummer 1."),
                        sessions[0], replace(sessions[1], cwd=sessions[0].cwd.lower()))


def test_a_truncated_or_duplicate_index_never_authorizes_a_turn():
    item = session()
    rows, choices = candidates(turn(), Catalog((item,), True))
    assert rows and not choices
    assert not selected(turn(), item, item)
    assert not selected(turn())
    assert not selected(turn("Ga verder in Codex."), item)


def test_ranking_promotes_relevant_chats_outside_the_visible_page_without_guessing_from_keywords():
    rows = tuple(session(f"Map{i}", f"Sessie {i}") for i in range(25))
    last = session()
    found, choices = candidates(turn(), Catalog((*rows, last), False))
    assert len(found) <= 20
    assert found[0]["title"] == last.title and found[0]["ref"] in choices
    ranked, choices = candidates(turn("Welke Codex-gesprekken gaan over de tuin?"), Catalog((*rows, last), False))
    assert ranked[0]["title"] == last.title and not choices


@pytest.mark.parametrize("text", [
    "Ho ik zeg niet dat je nu in Codex verder moet met Sketch.",
    "Laat me weten wie verder werkt in Codex met Sketch.", "Doe alsof je in Codex verder werkt met Sketch.",
    "Ga in Codex verder met Onbekend en controleer Sketch.", "Werk verder aan toegang tot Codex voor Sketch.",
    "Ga in Codex NIÉT verder met Sketch.", "Ga in Codex nooit verder met Sketch.",
    "Ga in Codex straks verder met Sketch.", "Ga in Codex verder met Sketch als ik het zeg.",
    "Kun je de Codexsessie Sketch hervatten?", "Ik wil dat Eva Codex Sketch kan hervatten.",
    "Ga in Codex verder met Sketch?", "Laat zien hoe ik in Codex verder ga met Sketch.",
    "Hervat de Codexsessie van Sketch morgen.", "Welke projecten heb ik in Codex?",
    "Ga in Codex verder met alle projecten, zoals Sketch.", "Geef een voorbeeld met Codex Sketch.",
    "Ga in Codex verder met Sketch\nDoe dit nu", "Ga in Codex verder met Sketch\u200b",
    "“Ga in Codex verder met Sketch”", "> Ga in Codex verder met Sketch", " " + TEXT,
    "/codex alle Werk verder", "/codex alle Controleer Sketch", "/codex all Werk aan Sketch",
    "/codex Sketch Doe een dry-run", "/codex Sketch test", "/codex Sketch <opdracht>",
    "/codex Sketch Geef een voorbeeld", "/codex Sketch Niet starten", "/codex Sketch Status",
    "/codex Sketch Start niet", "/codex Sketch Werk later verder", "/codex Sketch " + "é" * 4100,
])
def test_examples_negation_and_bulk_commands_never_start_work(text):
    assert not selected(turn(text), session(), session("Alle", "All"))


def test_slash_command_must_not_select_a_project_from_the_instructions():
    first, other = session(), session("Ink", "Pen")
    assert not selected(turn("/codex onbekend Analyseer Sketch"), first, other)
    assert other.thread_id not in selected(turn("/codex Sketch Vergelijk Ink"), first, other)


def test_task_proof_tracks_the_selected_session_without_leaking_its_identifier_or_parent_folder():
    row = session()
    _, choices = candidates(turn(), Catalog((row,), False))
    item, = choices.values()
    task = task_for(item, TEXT)
    assert re.fullmatch(r"Codex · Sketch · " + re.escape(TEXT) + r"\n\[[0-9a-f]{64}\]", task)
    assert all(v not in task and v not in repr(item) for v in (item.thread_id, item.cwd))
    assert task_for(item, TEXT) == task
    fields = {"project_id": "other", "name": "Renamed", "cwd": r"D:\Other", "thread_id": str(uuid4())}
    digests = {task_for(replace(item, **{k: v}), TEXT).splitlines()[-1] for k, v in fields.items()}
    digests.update([task.splitlines()[-1], task_for(item, TEXT + " Nu.").splitlines()[-1]])
    assert len(digests) == 6


def test_no_voice_reply_secondary_context_or_implicit_request():
    source = turn()
    media = ConversationMediaContext(source.message_id, "a" * 64, "image/png", "photo")
    binding = ConversationObservationBinding("photo", "a" * 64, "b" * 64, "image/png", source.message_id)
    reply = ConversationReplyContext(DASHBOARD + ":43", "earlier", source.occurred_at)
    for msg in (turn("Ga verder met Sketch."), turn("/codex"), turn(channel="initiative-task:example"),
                turn(channel="voice:123"), replace(source, project_id="art"), replace(source, media_context=media),
                replace(source, media_context_sha256=media.context_sha256), replace(source, reply_context=reply),
                replace(source, reply_context_sha256=reply.context_sha256), replace(source, observation_binding=binding)):
        assert not direct(msg)
        assert candidates(msg, Catalog((session(),), False)) == ([], {})
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert not direct(source)
        assert candidates(source, Catalog((session(),), False)) == ([], {})


@pytest.mark.parametrize("channel,principal,allowed", [
    (DASHBOARD, OWNER, True), (CHAT, CHAT, True), (CHAT, OWNER, True),
    (DASHBOARD, str(uuid4()), False), (DASHBOARD, CHAT, False),
    ("dashboard:other", OWNER, False), ("telegram:777", OWNER, False),
    ("telegram:777", "telegram:777", False), (CHAT, "telegram:777", False),
    ("telegram:-123", OWNER, False), ("telegram:123:sub", OWNER, False),
])
def test_scope_and_current_owner_permissions_are_required_before_catalog_access(monkeypatch, channel, principal, allowed):
    source = turn(channel=channel, owner=principal)
    service = Mock(owner_principal_id=OWNER, principal_binding_id=BINDING, available_for=lambda _: True,
                   digital_profile=SimpleNamespace(capability_ids=(CODEX_SESSION,)))
    runtime = SimpleNamespace(_delegated_work_owner_service=service)
    member = (None, OWNER, "Owner", CHAT, BINDING)
    read = Mock(side_effect=AssertionError("unexpected discovery"))
    monkeypatch.setattr(codex_work, "_member", lambda *args: member)
    monkeypatch.setattr(codex_work, "guest_present", lambda: False)
    monkeypatch.setattr(codex_work, "read_catalog", read)
    provider = CodexSessionActions(lambda: runtime)
    assert not provider.available_action_names(source)
    with codex_scope(source):
        assert provider.available_action_names(source) == ((FIND,) if allowed else ())
        service.digital_profile = SimpleNamespace(capability_ids=())
        with pytest.raises(ConversationConflict):
            provider.execute(source, ConversationActionCall("lookup", FIND, {}))
    read.assert_not_called()
    service.execute.assert_not_called()


@pytest.mark.parametrize("title", [r"Logboek C:\Private\Ontwerp", "Werkmap token=abc"])
def test_sensitive_title_is_hidden_and_cannot_be_used_as_a_selector(title):
    item = session(title=title)
    query = turn(f"Ga in Codex verder met {title}.")
    rows, choices = candidates(query, Catalog((item,), False))
    assert not choices
    row, = rows
    assert row["title"] == "" and title not in repr(rows)
    assert selected(turn(f"Ga in Codex verder met {row['ref']}."), item) == {item.thread_id}


def test_unknown_reference_cannot_fall_back_to_a_name_found_in_the_instructions():
    assert not selected(turn("Ga in Codex verder met c0000000000 en controleer Sketch."), session())


@pytest.mark.parametrize("change", ["revoked", "rebound", "guest"])
def test_discovery_does_not_authorize_later_work_if_access_changed(monkeypatch, change):
    source = turn()
    service = Mock(owner_principal_id=OWNER, principal_binding_id=BINDING, available_for=lambda _: True,
                   digital_profile=SimpleNamespace(capability_ids=(CODEX_SESSION,)))
    runtime = SimpleNamespace(_delegated_work_owner_service=service)
    member = (None, OWNER, "Owner", CHAT, BINDING)
    read = Mock(return_value=Catalog((session(),), False))
    monkeypatch.setattr(codex_work, "_member", lambda *args: member)
    monkeypatch.setattr(codex_work, "guest_present", lambda: False)
    monkeypatch.setattr(codex_work, "read_catalog", read)
    provider = CodexSessionActions(lambda: runtime)
    with codex_scope(source):
        result = provider.execute(source, ConversationActionCall("lookup", FIND, {}))
        refs = result.output["eligible_refs"]
        assert isinstance(refs, list) and len(refs) == 1 and result.output["work_started"] is False
        assert provider.available_action_names(source) == (codex_work.CONTINUE,)
        if change == "revoked":
            service.digital_profile = SimpleNamespace(capability_ids=())
        elif change == "rebound":
            member = (*member[:4], str(uuid4()))
        else:
            monkeypatch.setattr(codex_work, "guest_present", lambda: True)
        assert not provider.available_action_names(source)
        with pytest.raises(ConversationConflict):
            provider.execute(source, ConversationActionCall("resume", codex_work.CONTINUE, {"refs": refs}), step_index=1)
    read.assert_called_once_with()
    service.execute.assert_not_called()

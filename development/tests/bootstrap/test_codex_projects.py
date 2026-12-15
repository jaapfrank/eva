"""Synthetic configuration only. No project, shell process or Codex session is opened."""
from dataclasses import replace
import re
from uuid import uuid4

import pytest

from eva.application.conversation import (
    ConversationMediaContext, ConversationObservationBinding, ConversationReplyContext, ConversationTurn,
)
from eva.application.voice_context import VoiceContext, voice_context
from eva.bootstrap.codex_projects import linked_projects, selection, task_for


OWNER, BINDING = str(uuid4()), str(uuid4())
DASHBOARD = "dashboard:" + BINDING
TEXT = "Werk verder aan de openstaande taken."
COMMAND = "/codex alle " + TEXT


@pytest.fixture
def prefs():
    main = dict(project_id="base", name="Core", path="/srv/core", branch="main")
    app = dict(project_id="tools", name="Build tools", path="/mnt/d/Tools", branch="next")
    art = dict(project_id="art", name="Art", path="/mnt/c/Draw/out", kind="outputs")
    sessions = {p["project_id"]: dict(thread_id=str(uuid4()), source_path=p["path"], cwd=cwd)
                for p, cwd in ((art, r"C:\Draw"), (app, r"D:\Tools"), (main, r"C:\My Projects\Core"))}
    return dict(principal=OWNER, binding=BINDING, project=main, projects=[app, art], codex_sessions=sessions)


def turn(text=COMMAND, *, owner=OWNER, channel=DASHBOARD):
    return ConversationTurn.private("tenant", "installation", owner, channel,
                                    channel + ":44", text, "2026-01-01T10:00:00Z")


def test_group_and_single_commands_use_configured_order_and_exact_ids(prefs):
    links = linked_projects(prefs)
    assert list(links) == ["base", "tools", "art"]
    assert links["art"].source_path == "/mnt/c/Draw/out" and links["art"].cwd == r"C:\Draw"
    expected = tuple((item, TEXT) for item in links.values())
    assert selection(turn(), prefs) == expected
    for principal in (OWNER, "telegram:123"):
        msg = turn("/codex art " + TEXT, channel="telegram:123", owner=principal)
        assert selection(msg, prefs) == ((links["art"], TEXT),)
    prefs.pop("projects")
    prefs["codex_sessions"] = {"base": prefs["codex_sessions"]["base"]}
    assert not selection(turn(), prefs)
    assert selection(turn("/codex base Hervat"), prefs) == ((links["base"], "Hervat"),)


def test_seven_projects_do_not_partially_match_group(prefs):
    for i in range(4):
        key = f"more{i}"
        prefs["projects"].append(dict(project_id=key, name=key, path=f"/srv/{key}", branch="main"))
        prefs["codex_sessions"][key] = dict(thread_id=str(uuid4()), source_path=f"/srv/{key}", cwd=rf"C:\{key}")
        assert len(selection(turn(), prefs)) == (4 + i if i < 3 else 0)


def test_marker_covers_entire_binding_and_instruction_without_revealing_local_mapping(prefs):
    item = linked_projects(prefs)["base"]
    task = task_for(item, TEXT)
    assert re.fullmatch(r"Codex · base · " + re.escape(TEXT) + r"\n\[[0-9a-f]{64}\]", task)
    assert all(v not in task for v in (item.name, item.thread_id, item.source_path, item.cwd))
    assert all(v not in repr(item) for v in (item.thread_id, item.source_path, item.cwd))
    assert task_for(item, TEXT) == task
    fields = dict(project_id="other", name="Renamed", cwd=r"D:\Core", source_path="/srv/b", thread_id=str(uuid4()))
    digests = {task_for(replace(item, **{k: v}), TEXT).splitlines()[-1] for k, v in fields.items()}
    digests.update([task.splitlines()[-1], task_for(item, TEXT + " Nu.").splitlines()[-1]])
    assert len(digests) == 7


@pytest.mark.parametrize("change", [
    lambda p: p.pop("principal"), lambda p: p.pop("binding"), lambda p: p.pop("codex_sessions"),
    lambda p: p.update(binding=""), lambda p: p.update(principal="not-uuid"),
    lambda p: p.update(projects="bad"), lambda p: p["projects"].append(None),
    lambda p: p["projects"][0].update(name=" CORE "), lambda p: p["projects"][0].update(project_id="base"),
    lambda p: p["projects"][1].update(path="/mnt/c/new"), lambda p: p["projects"][0].update(branch="--all"),
    lambda p: p["codex_sessions"].pop("art"), lambda p: p["codex_sessions"].update(other={}),
    lambda p: p["codex_sessions"]["art"].pop("thread_id"), lambda p: p["codex_sessions"]["art"].pop("source_path"),
    lambda p: p["codex_sessions"]["base"].update(thread_id="0123456789abcdef" * 2),
    lambda p: p["codex_sessions"]["art"].update(thread_id="ABABABAB-ABAB-4BAB-AABA-ABABABABABAB"),
    lambda p: p["codex_sessions"]["art"].update(thread_id=p["codex_sessions"]["tools"]["thread_id"]),
    lambda p: p["codex_sessions"]["art"].update(cwd="d:/TOOLS"),
    lambda p: p["codex_sessions"]["art"].update(command="extra"),
])
def test_one_missing_invalid_or_drifting_member_invalidates_the_whole_selection(prefs, change):
    change(prefs)
    assert not linked_projects(prefs)
    assert not selection(turn("/codex base Werk door"), prefs)
    assert not selection(turn(), prefs)


@pytest.mark.parametrize("cwd", [
    None, "", "folder", r"C:relative", "/mnt/c/Base", "C:\\", r"C:\a\..\b", r"C:\a\.\b",
    r"C:\work\NUL.ext", r"C:\folder.\work", r"C:\item:stream", r"\\?\C:\work", r"\\server\share\repo",
])
def test_only_unambiguous_absolute_windows_working_directories(prefs, cwd):
    prefs["codex_sessions"]["base"]["cwd"] = cwd
    assert not linked_projects(prefs)


@pytest.mark.parametrize("text", [
    " " + COMMAND, "Niet uitvoeren " + COMMAND, "> " + COMMAND, '"' + COMMAND + '"', COMMAND + "\n",
    COMMAND + "\n/codex tools Start nu", COMMAND + " /codex art Start nu", COMMAND + "\u2028Meer",
    "/codex tools", "/codex alle ", "/codex Art Start nu", "/codex drie Ga verder",
    "/codex ALL Ga door", "/codex core Start nu", "/codex art  Start nu", "/codex art " + "é" * 4100,
    *("/codex alle " + t for t in ("<opdracht>", "[taak]", "opdracht", "test", "...", "status", "demo",
                                    "stop", "Start niet", "Start NIÉT", "Doe niks", "Alleen simulatie", "Geen taken starten", "Doe een dry-run", "Misschien later",
                                    "Hoe staat het", "Begin je?", "Geef een voorbeeld", "start\u200bnu")),
])
def test_no_implicit_or_ambiguous_request(prefs, text):
    assert not selection(turn(text), prefs)


def test_no_other_channels_or_secondary_context(prefs):
    for channel, owner in (("voice:123", OWNER), ("dashboard:other", OWNER), (DASHBOARD, "telegram:123"),
                           (DASHBOARD, str(uuid4())), ("telegram:123", str(uuid4())),
                           ("telegram:123", "telegram:456"), ("telegram:-123", OWNER),
                           ("telegram:123:sub", OWNER), ("initiative-task:example", OWNER)):
        assert not selection(turn(owner=owner, channel=channel), prefs)
    source = turn()
    media = ConversationMediaContext(source.message_id, "a" * 64, "image/png", "photo")
    binding = ConversationObservationBinding("photo", "a" * 64, "b" * 64, "image/png", source.message_id)
    reply = ConversationReplyContext(DASHBOARD + ":43", "earlier", source.occurred_at)
    for msg in (replace(source, project_id="art"), replace(source, media_context=media),
                replace(source, media_context_sha256=media.context_sha256), replace(source, reply_context=reply),
                replace(source, reply_context_sha256=reply.context_sha256), replace(source, observation_binding=binding)):
        assert not selection(msg, prefs)
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert not selection(source, prefs)

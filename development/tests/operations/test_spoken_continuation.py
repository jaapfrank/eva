"""Concurrent spoken revisions, local synthetic Core only."""
from threading import Event, Thread
from types import SimpleNamespace
import time

import pytest

from eva.application.direct_contact import UNBOUND_TURN
from eva.operations import spoken_continuation as growing
from eva.operations.appliance_realtime_voice import CodexVoiceCall, _LoopbackEvaVoiceBridge
from eva.operations.voice_speaker_routing import live_codex_reply


HEAD = "Heb je het verslag van ons overleg in de projectmap gevonden"
MID = HEAD + "? Zie je ook de bijlagen"
LAST = MID + "? Ik bedoel die van gisteren"


@pytest.mark.parametrize("revoke", [False, True])
def test_latest_pending_extension_rechecks_identity_without_replaying_work(revoke):
    calls, replies = [], {}
    entered, finish = Event(), Event()
    def core(prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            entered.set()
            assert finish.wait(3)
        return "Klaar", None

    svc = SimpleNamespace(private_pocket_handoff=None, _try_core_conversation_turn=core,
                          _foreground_work=SimpleNamespace(begin=lambda: 1, finish=lambda h: None))
    call = CodexVoiceCall("session", lambda: None)
    def prepare(service, text, session_id):
        return "speaker " + text, ("guest" if revoke and finish.is_set() else "owner"), None

    threads = []
    def launch(text):
        thread = Thread(target=lambda: replies.update({text: live_codex_reply(svc, call, text, prepare, timeout=4)}))
        threads.append(thread)
        thread.start()
    launch(HEAD)
    assert entered.wait(1)
    try:
        for speech in [HEAD + "? Zie je", MID, LAST]:
            launch(speech)
            with growing._CHANGED:
                assert growing._CHANGED.wait_for(
                    lambda: next(iter(call.extensions.values()))[0].latest == speech, timeout=1)
    finally:
        finish.set()
        for thread in threads:
            thread.join(5)
    assert all(not c.busy for rows in call.extensions.values() for c in rows)
    assert isinstance(replies[MID], growing.Superseded)
    assert calls[0] == "speaker " + HEAD
    if revoke:
        assert len(calls) == 1 and "Klaar" not in str(replies)
    else:
        assert len(calls) == 2 and HEAD not in calls[1]
        assert calls[1].endswith("Zie je ook de bijlagen? Ik bedoel die van gisteren")
        assert replies[LAST] == "Klaar"


def test_superseded_stream_completes_without_spoken_fallback():
    raw = _LoopbackEvaVoiceBridge._build_sse_completion_chunks("", "test")
    assert b"response.completed" in raw and b"response.output_text" not in raw
    assert b'"output": []' in raw


def test_do_not_split_a_subordinate_clause_or_new_question():
    assert not growing._extends(HEAD, HEAD + " of niet?")
    assert not growing._extends(HEAD, HEAD + ", doe dat dan morgen")
    assert growing._extends(HEAD, HEAD + ". Ik heb een aanvulling.")


def test_other_calls_members_and_guests_are_never_combined():
    svc = SimpleNamespace()
    entered, finish = Event(), Event()
    def submit(s, prompt, **kw):
        if prompt == HEAD:
            entered.set()
            assert finish.wait(3)
        return prompt, None
    def run(call, mode, person, words):
        return growing.deliver_once(svc, call, words, mode, person, words, time.monotonic() + 2,
                                    pytest.fail, submit)
    # Session objects are identity-bound, even when the displayed identifier matches.
    a = CodexVoiceCall("same", lambda: None)
    b = CodexVoiceCall("same", lambda: None)
    t = Thread(target=run, args=(a, "household_member", "p", HEAD))
    t.start()
    try:
        assert entered.wait(1)
        growing.note_guest_turn(a)
        assert run(a, "guest", None, MID) == (MID, None)
        assert run(b, "household_member", "p", MID) == (MID, None)
        # The same session crossed a speaker boundary, even without a display name.
        assert run(a, "household_member", "q", MID) == (UNBOUND_TURN + MID, None)
    finally:
        finish.set()
        t.join(3)
    assert all(not c.busy for rows in a.extensions.values() for c in rows)


@pytest.mark.parametrize("failure", ["error", "exception", "disconnect", "none"])
def test_failed_prefix_or_lost_request_never_admits_tail(failure):
    svc = SimpleNamespace()
    a = CodexVoiceCall("a", lambda: None)
    sent = []
    def submit(s, prompt, **kw):
        sent.append(prompt)
        if failure == "error":
            return None, "lost"
        if failure == "exception":
            raise ValueError()
        return "ok", None
    def verify():
        if failure == "disconnect":
            raise RuntimeError()
    def run(words):
        return growing.deliver_once(svc, a, words, "owner", None, words, time.monotonic() + 1,
                                    verify, submit)
    if failure == "exception":
        with pytest.raises(ValueError):
            run(HEAD)
    else:
        run(HEAD)
    if failure == "disconnect":
        with pytest.raises(RuntimeError):
            run(MID)
    else:
        run(MID)
    run(MID)
    run(LAST)
    assert len(sent) == (3 if failure == "none" else 1)
    assert sum(HEAD in s for s in sent) == 1
    assert sum("bijlagen" in s for s in sent) <= 1

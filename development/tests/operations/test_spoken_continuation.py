"""Concurrent spoken revisions, local synthetic Core only."""
from threading import Event, Thread
from types import SimpleNamespace
import time

import pytest

from eva.adapters.local_tokenizer import native_text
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
    assert all(not c.busy for key, rows in call.extensions.items() if isinstance(key, tuple) for c in rows)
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
    chain = native_text().speech_chain
    active = [SimpleNamespace(submitted=HEAD)]
    assert chain(HEAD + " of niet?", active) == -1
    assert chain(HEAD + ", doe dat dan morgen", active) == -1
    assert chain(HEAD + ". Ik heb een aanvulling.", active) == 0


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
    assert all(not c.busy for key, rows in a.extensions.items() if isinstance(key, tuple) for c in rows)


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


@pytest.mark.parametrize("failure", ["timeout", "lost", "exception", "empty", "new_guest", "superseded"])
def test_failed_or_obsolete_turn_cannot_clear_speaker_break(failure):
    call = SimpleNamespace(extensions={"core_turns": object()})
    growing.note_guest_turn(call)
    sent = []

    def submit(_, text, **kwargs):
        sent.append(text)
        if len(sent) == 1 and failure != "timeout":
            if failure == "exception":
                raise OSError("lost")
            if failure == "new_guest":
                growing.note_guest_turn(call)
            elif failure == "superseded":
                return growing.Superseded(), None
            elif failure == "empty":
                return "  ", None
            else:
                return None, "lost"
        return "ok", None

    def send(words, delay=1):
        return growing.deliver_once(None, call, words, "owner", None, words, time.monotonic() + delay,
                                   pytest.fail, submit)

    if failure == "exception":
        with pytest.raises(OSError):
            send("Eerste")
    else:
        send("Eerste", -1 if failure == "timeout" else 1)
    assert send("En die?") == ("ok", None)
    assert sent[-1] == UNBOUND_TURN + "En die?"
    send("Nu verder")
    assert sent[-1] == "Nu verder"


def test_repeated_words_do_not_replay_a_cached_answer_across_a_speaker_break():
    from eva.operations.voice_speaker_routing import run_deduped_voice_core_turn

    sent = []

    def core(text, **kwargs):
        sent.append(text)
        return "EarlierReply", None

    service = SimpleNamespace(_try_core_conversation_turn=core)
    call = CodexVoiceCall("fixture", lambda: None)

    def send(words):
        return growing.deliver_once(service, call, words, "owner", None, words, time.monotonic()+2,
                                   pytest.fail, run_deduped_voice_core_turn)

    assert send("Welke?") == ("EarlierReply", None)
    growing.note_guest_turn(call)
    assert send("Welke?") == (None, "unconfirmed")
    assert sent == ["Welke?"]
    send("En die?")
    assert sent[-1] == UNBOUND_TURN + "En die?"
    assert send("Welke?") == (None, "unconfirmed")
    assert len(sent) == 2


def test_speaker_change_while_waiting_does_not_join_the_old_prefix():
    call = CodexVoiceCall("fixture", lambda: None)
    sent = []

    def submit(_, text, **kwargs):
        sent.append(text)
        return "ok", None

    def send(words):
        return growing.deliver_once(None, call, words, "owner", None, words, time.monotonic()+1,
                                   pytest.fail, submit)

    send(HEAD)
    growing.note_guest_turn(call)
    assert send(MID) == (None, "unconfirmed")
    assert sent == [HEAD]
    send("Wat bedoel je?")
    assert sent[-1] == UNBOUND_TURN + "Wat bedoel je?"


def test_speaker_change_during_inflight_turn_blocks_both_old_result_and_duplicate():
    from eva.operations.voice_speaker_routing import run_deduped_voice_core_turn

    entered, finish = Event(), Event()
    requests, responses = [], []
    call = CodexVoiceCall("inflight", lambda: None)

    def core(text, **kwargs):
        requests.append(text)
        entered.set()
        assert finish.wait(5)
        return "EarlierReply", None

    service = SimpleNamespace(_try_core_conversation_turn=core)

    def send():
        return growing.deliver_once(service, call, "Welke?", "owner", None, "Welke?", time.monotonic()+3,
                                   pytest.fail, run_deduped_voice_core_turn)

    first = Thread(target=lambda: responses.append(send()))
    first.start()
    try:
        assert entered.wait(2)
        growing.note_guest_turn(call)
        assert send() == (None, "unconfirmed")
    finally:
        finish.set()
        first.join(3)
    assert responses == [(None, "unconfirmed")]
    assert send() == (None, "unconfirmed")
    assert requests == ["Welke?"]


@pytest.mark.parametrize("reason", ["late", "disconnect", "changed", "first_change"])
def test_failed_final_speaker_check_keeps_break_for_next_question(reason):
    call = CodexVoiceCall("late", lambda: None)
    if reason != "first_change":
        growing.note_guest_turn(call)
    entered, finish, done, closed = Event(), Event(), Event(), Event()
    requests = []

    def core(prompt, **kwargs):
        requests.append(prompt)
        if len(requests) == 1:
            entered.set()
            assert finish.wait(5)
        return "OudeUitkomst", None

    def prepare(service, text, session_id):
        changed = reason in ("changed", "first_change") and text == "Eerste vraag" and entered.is_set()
        return text, "guest" if changed else "owner", None

    svc = SimpleNamespace(private_pocket_handoff=None, _try_core_conversation_turn=core,
                          _foreground_work=SimpleNamespace(begin=lambda: 1, finish=lambda h: done.set()))
    result = []

    def first():
        token = growing.DISCONNECTED.set(closed)
        try:
            result.append(live_codex_reply(svc, call, "Eerste vraag", prepare, timeout=0.5 if reason == "late" else 4))
        finally:
            growing.DISCONNECTED.reset(token)

    worker = Thread(target=first)
    worker.start()
    try:
        assert entered.wait(3)
        if reason == "late":
            worker.join(2)
            assert not worker.is_alive()
        if reason == "disconnect":
            closed.set()
    finally:
        finish.set()
        worker.join(5)
    assert done.wait(3)
    assert result and "OudeUitkomst" not in result[0]
    entered.clear()  # The original owner is now verified again.
    assert live_codex_reply(svc, call, "En die?", prepare, timeout=3) == "OudeUitkomst"
    prefix = "" if reason == "first_change" else UNBOUND_TURN
    assert requests == [prefix + "Eerste vraag", UNBOUND_TURN + "En die?"]
    assert "OudeUitkomst" not in live_codex_reply(svc, call, "Eerste vraag", prepare, timeout=3)
    assert len(requests) == 2

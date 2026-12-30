"""Real turn boundaries, fake receivers. Never address a household device."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event

import pytest

from tests.api.test_appliance_wizard import _service
from tests.operations.test_voice_turn_delivery import WALL, run_js


def _with_voice_members(tmp_path, monkeypatch, *members):
    service = _service(tmp_path)
    # Recognition is evidence, not enrollment. Keep the directory independent
    # of the live observation so a changed or unknown speaker is still caught.
    directory = [{"member_id": member_id, "display_name": name, "status": "active",
                  "role": "gezinshoofd" if index == 0 else "gezin"}
                 for index, (member_id, name) in enumerate(members)]
    monkeypatch.setattr(service, "_read_household_view", lambda: {"members": directory})
    return service


def test_repetition_is_scoped_to_the_actual_speaker_device_and_exact_request(tmp_path, monkeypatch):
    s = _with_voice_members(tmp_path, monkeypatch, ("alpha", "A"), ("beta", "B"))
    seen = []
    observed = {"member_id": "alpha", "display_name": "A", "client_id": "a",
                "status": "household_voice_candidate", "matched": True}
    monkeypatch.setattr(s, "_recent_live_speaker_match", lambda **k: dict(observed))

    def run(payload, **kwargs):
        seen.append((payload["text"], payload["speaker_match"]["member_id"]))
        return {"ok": True, "reply_text": str(len(seen))}

    monkeypatch.setattr(s, "_handle_living_turn_inner", run)
    p = {"text": "Zet hem op 20", "channel": "🎙️ Live Spraak", "client_id": "a"}
    assert s.handle_living_turn(p)["reply_text"] == "1"
    assert s.handle_living_turn(p)["coalesced_duplicate"]
    assert s.handle_living_turn(dict(p, text="Zet hem op 20,5"))["reply_text"] == "2"
    assert s.handle_living_turn(dict(p, text="Zet hem op 20 maar niet nu"))["reply_text"] == "3"
    observed["member_id"] = "beta"
    assert s.handle_living_turn(p)["reply_text"] == "4"
    observed["client_id"] = "b"
    assert s.handle_living_turn(dict(p, client_id="b"))["reply_text"] == "5"
    assert s.handle_living_turn(p).get("reply_text") != "4"
    assert len(seen) == 5
    s.record_wyoming_speaker_binding("Zet hem op 20", observed)
    for value in ("20,5", "20 maar niet nu", "-20", "2"):
        assert s._consume_wyoming_speaker_binding("Zet hem op " + value) is None
    assert s._consume_wyoming_speaker_binding("ZET hem op 20!") == observed


def test_timeout_and_speaker_change_do_not_repeat_or_reveal_a_turn(tmp_path, monkeypatch):
    s = _with_voice_members(tmp_path, monkeypatch, ("alpha", "A"), ("beta", "B"))
    entered, finish = Event(), Event()
    observed = {"member_id": "alpha", "client_id": "a", "status": "household_voice_candidate"}
    monkeypatch.setattr(s, "_recent_live_speaker_match", lambda **k: dict(observed))
    monkeypatch.setattr("eva.operations.stage_turns._WAIT_SECONDS", .01)
    runs = []

    def slow(*args, **kwargs):
        runs.append(True)
        entered.set()
        assert finish.wait(3)
        return {"ok": True, "reply_text": "private"}

    monkeypatch.setattr(s, "_handle_living_turn_inner", slow)
    p = {"text": "Lees voor", "channel": "voice", "client_id": "a"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(s.handle_living_turn, p)
        try:
            assert entered.wait(1)
            assert not s.handle_living_turn(p)["ok"]
            observed["member_id"] = "beta"
        finally:
            finish.set()
        assert "private" not in str(first.result())
    assert len(runs) == 1


@pytest.mark.parametrize("text", [
    "Open het wandscherm niet", "Laat het dashboard zien als voorbeeld in je uitleg",
    "Stop alle taken", "Wat heb je vandaag gedaan?",
    "Kun je stoppen met al mijn opdrachten als taken op te vatten?",
    "Ik zie niks op de camera. Kun je dat controleren?",
    "Welke taken moet ik vandaag nog doen?",
    "Stuur mijn weekoverzicht niet naar Telegram",
    "Ik vind het weekoverzicht in de app niet fijn.",
    "Zet geen appels op het boodschappenlijstje",
    "Wat als ik zeg zet melk op het boodschappenlijstje",
    "Zet melk op het boodschappenlijstje en bel me",
])
def test_no_shortcut_steals_a_conversation_or_sends_an_unrequested_message(tmp_path, monkeypatch, text):
    s = _service(tmp_path)
    s.dry_run_apply = False
    called, writes = [], []
    hub = s._integration_hub()
    monkeypatch.setattr(s, "_integration_hub", lambda: hub)
    monkeypatch.setattr(s._fastpath, "_hub", lambda: hub)
    monkeypatch.setattr(hub, "handle_family_board_tool", lambda req: writes.append(req) or {"ok": True})
    monkeypatch.setattr("eva.operations.personal_briefing_daemon.PersonalBriefingService.build_and_deliver_briefing",
                        lambda *a, **k: writes.append(k) or {})
    monkeypatch.setattr(s._fastpath, "_ha_connection_params", lambda *a, **k: None)

    def fake(**kwargs):
        called.append(json.loads(kwargs["body"])["text"])
        return 200, {}, iter([b'{"contract":"EvaInternalGroundedReply/v1","text":"Prima."}\n'])

    monkeypatch.setattr(s, "open_dashboard_stream", fake)
    events = [json.loads(e) for e in s.stream_living_turn_ndjson({"text": text, "defer_stage_snapshot": True})]
    assert writes == []
    assert called == [text], events[-1]
    assert events[-1]["reply_text"] == "Prima."


def test_wall_busy_enter_retains_draft_and_only_a_terminal_answer_can_be_spoken():
    send = WALL[WALL.index("async function enqueueClauseSpeech"):WALL.index("function noteWallSpokenTurnActivity")]
    start = WALL.index("$('eva-quick-input').addEventListener('keydown'")
    end = "\n  });"
    enter = WALL[start:WALL.index(end, start) + len(end)]
    clean = WALL[WALL.index("function sanitizeSpeechClause"):WALL.index("function fetchSpeechBlob")]
    run_js(r"""
    const assert = require('node:assert/strict');
    let evaBusy = true, evaSpeaking = false, currentSpeechAudio = null, wakeEnabled = false;
    const field = {value:'tweede', addEventListener(k,f){this.enter=f}, classList:{add(){},remove(){}}};
    const $ = x=>field, wallClientId='test', touchActivity=()=>{}, fetchSnapshot=async()=>{};
    const answers=[], audio=[], showEvaReply=t=>answers.push(t), fetchSpeechBlob=async t=>t;
    const playSpeechBlob=async blob=>{assert.ok(blob.length<=1400);audio.push(blob)};
    let requests=0, wire='';
    const fetch=async()=>{requests++;return new Response(wire)};
    """ + clean + send + enter + r"""
    (async()=>{
      field.enter({key:'Enter',target:field});
      assert.equal(field.value,'tweede'); assert.equal(requests,0);
      evaBusy=false;
      for(const data of ['', '{"type":"delta","text":"Klaar"}\n', '{"type":"error"}',
                         '{"type":"final","ok":false,"reply_text":"Klaar"}']){
        wire=data;
        await sendEvaTextTurn('test');
        assert.equal(evaBusy,false); assert.deepEqual(audio,[]);
      }
      const full='Bloemen! '.repeat(202).trim();
      wire='{"type":"delta","text":"niet voorlezen"}\n'+JSON.stringify({type:'final',reply_text:full});
      await sendEvaTextTurn('test');
      assert.equal(answers.at(-1),full);
      assert.equal(audio.join(' ').replace(/\s+/g,' '),full);
      assert.equal(requests,5);
    })().catch(e=>{console.error(e);process.exitCode=1});
    """)


def test_real_stream_is_bound_to_speaker_and_rechecks_before_output(tmp_path, monkeypatch):
    s = _with_voice_members(tmp_path, monkeypatch, ("alpha", "A"), ("beta", "B"))
    s.dry_run_apply = False
    observed = {"member_id": "alpha", "display_name": "A", "client_id": "a",
                "status": "household_voice_candidate", "matched": True}
    monkeypatch.setattr(s, "_recent_live_speaker_match", lambda **k: dict(observed))
    monkeypatch.setattr(s, "_guest_stage_reply", lambda *a: {"ok": True, "reply_text": "gast"})
    monkeypatch.setattr(s._fastpath, "try_fast_conversational_turn", lambda *a, **k: None)
    calls = []

    def fake(**kwargs):
        calls.append(kwargs["body"])
        if len(calls) == 2:
            observed["member_id"] = "beta"
        return 200, {}, iter([b'{"contract":"EvaInternalGroundedReply/v1","text":"private"}\n'])

    monkeypatch.setattr(s, "open_dashboard_stream", fake)
    p = {"text": "Lees voor", "channel": "Live Spraak", "client_id": "a", "defer_stage_snapshot": True}

    def stream(**kw):
        return [json.loads(e) for e in s.stream_living_turn_ndjson(dict(p, **kw))]

    assert stream(client_id="b", speaker_match=dict(observed))[-1]["reply_text"] == "gast"
    assert stream()[-1]["reply_text"] == "private"
    assert stream()[-1]["coalesced_duplicate"]
    assert "private" not in repr(stream(text="Nog een vraag"))
    assert len(calls) == 2


def test_stage_failure_returns_to_idle_and_a_single_final_can_speak():
    from tests.operations.test_voice_turn_delivery import STAGE

    send = STAGE[STAGE.index("async function sendLivingTurn"):STAGE.index("function openDrawer(")]
    run_js(r"""
    const assert = require('node:assert/strict');
    let livingTurnInFlight=false, evaThinkingNow=false, waveUntil=0, wire='', requests=0;
    const window={}, liveCallSession=null, astraStream=null, evaClientId='private', stage={};
    const noop=()=>{}, markLocalInteraction=noop, stopSpeaking=noop, setBackgroundStatusBanner=noop,
      canUseUnifiedCodexVoice=()=>false, touchConversationActivity=noop, refreshStage=async()=>{},
      appendTranscriptTurn=noop, stripSpokenMarkdown=t=>t;
    const speech=[], enqueueSpeechClause=t=>speech.push(t), fields={};
    const $=k=>fields[k]??={}, fetch=async()=>{requests++;return new Response(wire)};
    """ + send + r"""
    (async()=>{
      for (const data of ['', '{"type":"delta","text":"Klaar"}\n', '{"type":"error"}',
                         '{"type":"final","ok":false,"reply_text":"Klaar"}']){
        wire=data;
        await sendLivingTurn({text:'hoi'});
        assert.match($('eva-subtitle').textContent,/geen bevestigd/);
        assert.equal($('btn-send').disabled,false);
        assert.equal(livingTurnInFlight,false);
        assert.deepEqual(speech,[]);
      }
      wire='{"type":"final","ok":true,"reply_text":"Echt klaar."}';
      await sendLivingTurn({text:'hoi'});
      assert.deepEqual(speech,['Echt klaar.']);
      assert.equal(requests,5);
    })().catch(e=>{console.error(e);process.exitCode=1});
    """)


@pytest.mark.parametrize("failure", [False, True])
def test_unconfirmed_action_cannot_finish_as_completed(tmp_path, monkeypatch, failure):
    s = _service(tmp_path)

    def fake(*args):
        if failure:
            raise TimeoutError
        return {"ok": True, "verified": False, "fout_nl": "Onbevestigd."}

    monkeypatch.setattr(s._fastpath, "execute_fast_tool", fake)
    assert not s.execute_fast_action({"tool": "snel_huis_lezen_of_bedienen"})["ok"]
    row, = s._integration_hub().get_task_ledger()["items"]
    assert row["status"] == "failed"


def test_stage_uses_registered_signals_and_private_board_checks(tmp_path):
    from eva.operations.appliance_setup import ApplianceSetupError

    s = _service(tmp_path)
    assert s.living_stage_snapshot()["organism"] == {
        "mood": None, "drives": {"energy_pct": None}, "jarvis_actions": [],
    }
    s.mutate_stage_family_board({"kind": "grocery", "text": "Test"})
    action = s.living_stage_snapshot()["organism"]["jarvis_actions"][0]["action_id"]
    s.set_guest_mode(enabled=True)
    assert not s.living_stage_snapshot()["organism"]["jarvis_actions"]
    with pytest.raises(ApplianceSetupError):
        s.decide_stage_jarvis_action(action, {"decision": "confirm"})
    s.set_guest_mode(enabled=False)
    s.mutate_stage_family_board({"kind": "grocery", "text": "Test 2"})
    with pytest.raises(ApplianceSetupError):
        s.decide_stage_jarvis_action(action, {"decision": "confirm"})
    new = s.living_stage_snapshot()["organism"]["jarvis_actions"][0]["action_id"]
    result = s.decide_stage_jarvis_action(new, {"decision": "confirm"})
    assert result["open_count"] == 2
    assert not result["stage"]["organism"]["jarvis_actions"]


def test_activity_drawer_uses_only_status_and_time_and_redacts_guests():
    from tests.operations.test_voice_turn_delivery import STAGE

    branch = STAGE[STAGE.index("if (kind === 'organism')"):STAGE.index("if (kind === 'voice_engine')", STAGE.index("if (kind === 'organism')"))]
    run_js(r"""
    const assert=require('node:assert/strict');
    const fields={}, $=k=>fields[k]??={};
    function render(stage,kind='organism'){""" + branch + r"""}
    render({});
    assert.match($('drawer-body').innerHTML,/niet beschikbaar/);
    const stage={tasks:{items:[]},autonomy:{thoughts:[{tekst:'secret'}]}};
    render(stage);
    assert.match($('drawer-body').innerHTML,/Nog geen activiteit/);
    stage.tasks.items.push({status:'failed',updated_epoch_ms:1767121200000,prompt:'secret'});
    render(stage);
    assert.match($('drawer-body').innerHTML,/Mislukt/);
    assert.match($('drawer-body').innerHTML,/2025/);
    assert.doesNotMatch($('drawer-body').innerHTML,/secret/);
    stage.household={guest_mode_active:true};
    render(stage);
    assert.match($('drawer-body').textContent,/afgeschermd/);
    """)


def test_saved_skill_requires_intent_and_never_uses_guest_permissions(tmp_path, monkeypatch):
    s = _service(tmp_path)
    seen = []
    monkeypatch.setattr(s._fastpath, "_try_fast_saved_capability", lambda text, low: seen.append(text))
    monkeypatch.setattr(s._fastpath, "_ha_connection_params", lambda *a, **k: None)
    for text, guest in [("Hoe werkt de testvaardigheid?", False), ("Die testvaardigheid is leuk.", False),
                        ("Gebruik de testvaardigheid niet", False), ("Draai de testvaardigheid", True),
                        ("Voer de testvaardigheid uit", False)]:
        s._fastpath.try_fast_conversational_turn(text, guest_mode=guest)
    assert seen == ["Voer de testvaardigheid uit"]


def test_briefing_receipt_distinguishes_display_from_delivery(tmp_path, monkeypatch):
    s = _service(tmp_path)
    monkeypatch.setattr("eva.application.household_head_settings.HouseholdHeadSettings.status", lambda *a: {
        "members": [{"display_name": "A", "status": "active", "member_id": "member", "role": "gezin"}]})
    sent = []
    def build(self, **kw):
        sent.append(kw["deliver_telegram"])
        return {"ok": True, "text_nl": "Overzicht.", "telegram_delivered": False}

    monkeypatch.setattr("eva.operations.personal_briefing_daemon.PersonalBriefingService.build_and_deliver_briefing", build)
    run = s._fastpath.try_fast_conversational_turn
    shown = run("Toon mijn weekoverzicht", owner_name="A")
    assert shown and shown["reply_text"] == "Overzicht."
    reply = run("Stuur mijn weekoverzicht naar Telegram", owner_name="A")
    assert reply and reply["verified"] is False and "niet bevestigd" in reply["reply_text"]
    assert sent == [False, True]


@pytest.mark.parametrize("hint", [
    {"status": "household_voice_candidate", "member_id": "owner-jaap", "display_name": "Jaap", "similarity_pct": 99},
    {"member_id": "owner-jaap"}, {"status": "other", "member_id": "owner-jaap"}, {},
])
def test_paired_screen_cannot_assert_owner_identity_without_matching_observation(tmp_path, monkeypatch, hint):
    from tests.api.test_appliance_wizard import _paired_client

    s = _service(tmp_path)
    client = _paired_client(s)
    monkeypatch.setattr(s, "_runtime_health", lambda: {"core_ready": True})
    monkeypatch.setattr(s, "_recent_live_speaker_match", lambda **kw: None)
    calls = []

    def core(text, *, audience_mode="owner", **kw):
        calls.append((text, audience_mode))
        return "guest" if audience_mode == "guest" else "private", None

    monkeypatch.setattr(s, "_try_core_conversation_turn", core)
    response = client.post("/internal/v1/appliance/living/turn", json={
        "channel": "🎙️ Live Spraak", "client_id": "test-stage", "text": "Wie praat er nu tegen jou?",
        "speaker_match": hint,
    })
    assert response.status_code == 200 and response.json()["reply_text"] == "guest"
    assert calls == [("Wie praat er nu tegen jou?", "guest")]


def test_short_voice_action_uses_observed_name_and_preserves_receipt(tmp_path, monkeypatch):
    s = _with_voice_members(tmp_path, monkeypatch, ("owner-test", "Alex"))
    current = {"client_id": "a", "status": "household_voice_candidate",
               "member_id": "owner-test", "display_name": "Alex"}
    monkeypatch.setattr(s, "_recent_live_speaker_match", lambda **kw: current)
    seen = []

    def shortcut(*a, **kw):
        seen.append(kw["owner_name"])
        return {"reply_text": "Geen bevestiging", "verified": False}

    monkeypatch.setattr(s._fastpath, "try_fast_conversational_turn", shortcut)
    response = s.handle_living_turn({"channel": "Live Spraak", "client_id": "a",
                                     "text": "Stuur mijn weekoverzicht naar Telegram"})
    assert seen == ["Alex"] and response["verified"] is False


def test_same_name_never_selects_someone_elses_telegram_or_pairing_role(tmp_path, monkeypatch):
    s = _service(tmp_path)
    people = [
        {"display_name": "A", "status": "active", "member_id": "first", "role": "gezinshoofd"},
        {"display_name": "a", "status": "active", "member_id": "other", "role": "gezin"},
    ]
    monkeypatch.setattr("eva.application.household_head_settings.HouseholdHeadSettings.status",
                        lambda *a, **k: {"members": people})
    sent = []

    def build(self, **kw):
        sent.append((kw["target_person"], kw["caller_member_id"], kw["caller_role"]))
        return {"ok": True, "text_nl": "Overzicht.", "telegram_delivered": True}

    monkeypatch.setattr("eva.operations.personal_briefing_daemon.PersonalBriefingService.build_and_deliver_briefing", build)
    run = s._fastpath.try_fast_conversational_turn
    text = "Stuur mijn weekoverzicht naar Telegram"
    assert run(text, owner_name="A") is None
    assert run(text, owner_name="A", speaker_member_id="missing") is None
    assert not sent
    observed = {"client_id": "a", "status": "household_voice_candidate",
                "member_id": "other", "display_name": "A", "matched": True}
    monkeypatch.setattr(s, "_recent_live_speaker_match", lambda **kw: dict(observed))
    monkeypatch.setattr(s, "living_stage_snapshot", lambda **kw: {})
    out = s.handle_living_turn({"text": text, "client_id": "a", "channel": "Live Spraak"})
    assert out["verified"] and sent == [("other", "other", "gezin")]
    assert s._fastpath._try_fast_headless_ha_pairing_turn(
        "op de hue knop gedrukt", owner_name="A", speaker_member_id="other") is None

"""Run the browser event handlers with a synthetic call and no external network."""
import json
import shutil
import subprocess

import pytest

from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML as STAGE
from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML as WALL
from tests.api.test_appliance_wizard import _service


def test_questions_and_replies_do_not_create_task_entries(tmp_path, monkeypatch):
    service = _service(tmp_path)
    hub = service._integration_hub()
    work = hub.start_task_entry(prompt="Synthetic", channel="synthetic")
    before = hub.task_ledger_file.read_bytes()
    monkeypatch.setattr(service._fastpath, "try_fast_conversational_turn",
                        lambda *a, **k: {"reply_text": "Ik zou voor blauw gaan."})
    question = {"text": "Welke kleur vind jij het mooist?", "channel": "Gesprek"}
    assert "blauw" in service.handle_living_turn(question)["reply_text"]
    stream = list(service.stream_living_turn_ndjson(dict(question, text="Hoe gaat het vandaag met je?")))
    assert json.loads(stream[-1])["type"] == "final"
    assert hub.task_ledger_file.read_bytes() == before
    assert hub.get_task_ledger()["items"][0]["task_id"] == work


def run_js(script):
    binary = shutil.which("node")
    if binary is None:
        pytest.skip("Node is required for voice browser events")
    subprocess.run([binary, "-"], text=True, input=script, check=True, timeout=10)


@pytest.mark.parametrize("html, end", [(STAGE, "        await pc.setRemoteDescription"),
                                       (WALL, "    sess.connectTimer = setTimeout")], ids=["stage", "wall"])
@pytest.mark.parametrize("gemini", [False, True], ids=["codex", "gemini"])
def test_speech_is_never_an_action_receipt_or_retry(html, end, gemini):
    start = html.index("dc.onmessage = async")
    handler = html[start:html.index(end, start)]
    promise = STAGE.split("const UNBACKED_PROMISE_RE = ", 1)[1].splitlines()[0]
    run_js("const UNBACKED_PROMISE_RE = " + promise + """
    const assert = require('node:assert/strict');
    const noop = () => {}, resolved = async () => {}, banner = [], requests = [], sent = [], timers = [];
    const touchConversationActivity = noop, touchWallLiveActivity = noop, stopSpeaking = noop,
      showEvaReply = noop, noteWallSpokenTurnActivity = noop, appendTranscriptTurn = noop,
      noteSpokenTurnActivity = noop, setBackgroundStatusBanner = text => banner.push(text),
      fetchSnapshot = resolved, refreshStage = resolved, pollBackgroundWorkReturns = resolved,
      drainLiveVoiceFollowups = resolved, waitForWebrtcPlaybackDrain = resolved,
      setTimeout = fn => timers.push(fn), clearTimeout = noop, $ = () => ({}), window = {};
    let gemini = """ + json.dumps(gemini) + """;
    const isPocketMode = false, displayCall = true, sess = {ready: true, protocol: 'codex_v3', claimedToolCalls: new Set()}, evaClientId = 'client', wallClientId = 'wall';
    const wire = {liveSess: sess, micActive: true, evaTranscriptBuf: '', claimedToolCalls: new Set()};
    const dc = {readyState:'open', send: msg => sent.push(JSON.parse(msg))};
    const fetch = async url => {requests.push(url); return {ok:true, json:async () => ({})}};
    let sharedVoiceWire = wire, liveCallSession = sess, wallLiveSession = sess, isCodexV3 = true;
    let evaThinkingNow = false, ttsSpeaking = false, evaSpeaking = false;
      let stopped = 0;
      const stopWallLiveCall = () => stopped++, stopRealtimeLiveCall = stopWallLiveCall;
    """ + handler + """
    const emit = (type, opts={}) => dc.onmessage({data:JSON.stringify({type, ...opts})});
    const done = (role, transcript) => emit('turn.done', {turn:{role, transcript}});
    (async () => {
      await done('user', 'Kun je dit straks voor me regelen?');
      await done('assistant', 'Ik ga het regelen. Ik pak het op.');
      await done('user', 'Wat staat er nu in de agenda?');
      await emit('delegation.created');
      const lostReply = timers.pop();
      await done('assistant', 'Ik heb nog geen antwoord.');
      await lostReply();
      assert.equal(requests.length, 0);
      assert(!banner.some(text => text.includes('uitgevoerd')));
      assert(!wire.hadDelegation && !sess.hadDelegation && !sess.delegationRunning);
      await emit('delegation.created');
      await timers.pop()();
      assert.equal(stopped, 1);
      // Switch to the direct OpenAI handler for duplicate function calls.
      gemini = isCodexV3 = false;
      sess.protocol = 'openai_realtime';
      const action = {name:'vraag_eva',call_id:'abc',arguments:'{"verzoek":"Lees de temperatuur"}'};
      await emit('response.function_call_arguments.done', action);
      await emit('response.function_call_arguments.done', action);
      assert.equal(requests.length, 1);
      assert(JSON.parse(sent[0].item.output).fout);
      await emit('response.function_call_arguments.done', {name:'zet_visite_modus',call_id:'empty'});
      assert.equal(requests.length, 1);
      sess.userBuf = sess.lastUserTranscript = 'Zet het privéschild uit';
      await emit('response.function_call_arguments.done',
        {name:'zet_visite_modus',call_id:'shield',arguments:'{"actief":false}'});
      assert.equal(requests.length, 1);
      liveCallSession = wallLiveSession = null;
      await emit('response.function_call_arguments.done', {...action,call_id:'stale'});
      assert.equal(requests.length, 1);
    })().catch(error => {console.error(error); process.exitCode = 1});
    """)


def test_hybrid_interim_correction_is_display_only():
    start = STAGE.index("sr.onresult = async ev =>")
    run_js("""
    const assert = require('node:assert/strict'), sr = {}, sess = {}, liveCallSession = sess, seen = [];
    const touchConversationActivity = () => {}, $ = () => ({}), dispatchUtterance = async text => seen.push(text);
    let srHealthy = false, turnBusy = false, ttsSpeaking = false;
    """ + STAGE[start:STAGE.index("sr.onerror", start)] + """
    const result = (transcript,isFinal) => sr.onresult({resultIndex:0, results:[{0:{transcript}, isFinal}]});
    (async () => {
      await result('Zet het licht aan', false);
      await new Promise(resolve => setTimeout(resolve, 1000));
      await result('Zet het licht aan de overkant uit', true);
      assert.deepEqual(seen, ['Zet het licht aan de overkant uit']);
    })().catch(error => {console.error(error); process.exitCode = 1});
    """)


def test_stream_preserves_correction_and_defers_the_stage(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.dry_run_apply = False
    monkeypatch.setattr(service, "_stage_guest", lambda *_: False)
    monkeypatch.setattr(service, "_detect_module_or_hey_eva_intent", lambda _: None)
    monkeypatch.setattr(service._fastpath, "try_fast_conversational_turn", lambda *a, **k: None)
    snapshots, sent = [], []
    monkeypatch.setattr(service, "living_stage_snapshot", lambda **kw: snapshots.append(kw))

    def core(**request):
        sent.append(json.loads(request["body"])["text"])
        return 200, {}, iter([b'{"contract":"EvaInternalGroundedReply/v1","text":"Prima."}\n'])

    monkeypatch.setattr(service, "open_dashboard_stream", core)
    text = "Gedachte. " * 105 + "Alleen advies, niets wijzigen."
    events = [json.loads(row) for row in service.stream_living_turn_ndjson({
        "text": text, "defer_stage_snapshot": True,
    })]
    assert sent == [text] and not snapshots
    assert events[-1]["reply_text"] == "Prima." and events[-1]["stage"] is None


@pytest.mark.parametrize("unified", (True, False))
def test_spoken_answer_never_queues_behind_filler_or_refresh(unified):
    start = STAGE.index("async function _sendLivingTurnImpl")
    run_js("const unified = " + json.dumps(unified) + r""";
    const assert = require('node:assert/strict');
    const noop = () => {}, astraStream = null, liveCallSession = null, stage = {}, window = {};
    const audioEnabled = true, evaClientId = 'client', $ = () => ({}), markLocalInteraction = noop,
      stopSpeaking = noop, appendTranscriptTurn = noop, setBackgroundStatusBanner = noop,
      canUseUnifiedCodexVoice = () => unified, ensureUnifiedVoiceWire = async () => {},
      stripSpokenMarkdown = text => text, sequence = [], enqueueSpeechClause = text => sequence.push(text),
      refreshStage = async () => sequence.push('refresh');
    let evaThinkingNow = false, waveUntil = 0;
    async function fetch(url, request) {
      assert.equal(JSON.parse(request.body).defer_stage_snapshot, true);
      const lines = [{type:'filler',text:'Ik kijk even…'}, {type:'delta',text:'Mooi.'},
        {type:'speech_clause',text:'Mooi.'}, {type:'final',reply_text:'Mooi.'}];
      const value = new TextEncoder().encode(lines.map(row => JSON.stringify(row) + '\n').join('') + '\n');
      return {ok:true,body:{getReader:() => ({read: async () => ({done:true,value})})}};
    }
    """ + STAGE[start:STAGE.index("// --- 6. Guided", start)] + """
    _sendLivingTurnImpl({text:'Wat vind je ervan?'}).then(() => {
      assert.deepEqual(sequence, ['Mooi.', 'refresh']);
    }).catch(error => {console.error(error); process.exitCode = 1});
    """)


@pytest.mark.parametrize("audience", ("owner", "guest"))
def test_shared_helper_never_truncates_a_correction(tmp_path, monkeypatch, audience):
    service = _service(tmp_path)
    sent = []

    def core(**request):
        sent.append(json.loads(request["body"])["text"])
        return 200, {}, iter([b'{"contract":"EvaInternalGroundedReply/v1","text":"Prima."}\\n'])

    monkeypatch.setattr(service, "open_dashboard_stream", core)
    text = "Gedachte. " * 105 + "Alleen advies, niets wijzigen."
    service._try_core_conversation_turn(text, audience_mode=audience)
    _, error = service._try_core_conversation_turn("🎶" * 1025, audience_mode=audience)
    assert error == "message_too_long" and sent == [text]

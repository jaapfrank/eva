"""Wall speech timing and provider boundaries without contacting a speech service."""
from tests.api.test_appliance_wizard import _paired_client, _service
from tests.operations.test_voice_turn_delivery import WALL, run_js


def test_wall_prefetch_cannot_charge_even_after_audio_opt_in(tmp_path, monkeypatch):
    service = _service(tmp_path)
    client = _paired_client(service)
    route = "/internal/v1/appliance/living/speech"
    state = dict(service._load_state(), realtime_voice={"allow_paid_audio_api": True})
    monkeypatch.setattr(service, "_load_state", lambda: state)
    keys = []
    monkeypatch.setattr("eva.operations.appliance_setup.synthesize_neural_dutch_mp3", lambda *a, **k: None)
    monkeypatch.setattr(service, "_find_realtime_api_key", lambda kind: keys.append(kind))
    assert client.post(route, json={"wall_part": "Een vervolg."}).status_code == 204
    assert keys == []
    assert client.post(route, json={"text": "Volledig."}).status_code == 204
    assert keys == ["openai"]


def test_wall_speech_starts_at_a_sentence_and_fetches_only_one_ahead():
    speech = WALL[WALL.index("function sanitizeSpeechClause"):WALL.index("async function sendEvaTextTurn")]
    run_js(speech + r"""
    const assert = require("node:assert/strict");
    const tick = () => new Promise(resolve => setImmediate(resolve));
    const window = {}, snapshot = {wall_speech_parts:true}, requests = [], playing = [];
    let currentSpeechAudio = null, evaSpeaking = false;
    const fetch = async (_, {body, signal}) => {
      const data = JSON.parse(body);
      requests.push({data, signal});
      return {ok:true, blob:async () => ({text:data.wall_part || data.text, size:300})};
    };
    const URL = {createObjectURL: blob=>blob.text, revokeObjectURL(){}};
    class Audio {
      constructor(text){ this.text = text; }
      async play(){ playing.push(this.text); }
      pause(){ this.onpause(); }
    }
    (async () => {
      const first = "Wat fijn dat je er weer bent! Ik heb alles voor morgen klaargezet.";
      const full = first + " Morgen beginnen we om 8.30 uur.".repeat(100);
      let done = enqueueClauseSpeech(full);
      await tick();
      assert.deepEqual(playing, [first]);
      assert.equal(requests.length, 2);
      assert.equal(requests[0].data.wall_part, first);
      assert.ok(requests[1].data.wall_part.length <= 1300);
      cancelWallSpeech();
      await done;
      assert.ok(requests[1].signal.aborted);
      assert.deepEqual(playing, [first]);
      assert.equal(evaSpeaking, false);

      requests.length = playing.length = 0;
      done = enqueueClauseSpeech(full);
      await tick();
      while (currentSpeechAudio) {
        assert.ok(requests.length <= playing.length + 1);
        currentSpeechAudio.onended();
        await tick();
      }
      await done;
      assert.equal(playing.join(" "), full);
      assert.ok(requests.every(r => !("text" in r.data)));

      snapshot.wall_speech_parts = false;
      requests.length = playing.length = 0;
      done = enqueueClauseSpeech(full);
      await tick();
      assert.equal(requests.length, 1);
      assert.equal(requests[0].data.text, full.slice(0, full.lastIndexOf(" ",1300)));
      cancelWallSpeech();
      await done;
      assert.equal(requests.length, 1);
    })().catch(e=>{console.error(e);process.exitCode=1});
    """)

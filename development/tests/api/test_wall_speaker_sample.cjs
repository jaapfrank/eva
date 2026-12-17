const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/dashboard_static/eva-voice.js'), 'utf8');

function monitor(fetcher = async () => ({status:'no_speech'})) {
  const window = { AudioContext: function() {} }, requests = [], matches = [];
  let paused = false;
  vm.runInNewContext(source, {
    window, AbortController, setTimeout, clearTimeout, btoa,
    fetch: async (url, opts) => {
      assert.equal(url, '/internal/v1/appliance/living/voice-check');
      const body = JSON.parse(opts.body);
      requests.push(body);
      const match = await fetcher(opts.signal);
      return {ok:true, json:async () => ({match})};
    }
  });
  const session = { speakerMon: window.createEvaLiveSpeakerMonitor({}, {
    ctx: {sampleRate:16000}, clientId:'wall', sharedFrames:true,
    isPaused: () => paused, onMatch: m => matches.push(m)
  }) };
  const verifier = window.createEvaWakeVerifier({session: () => session});
  const frame = new Int16Array(320).fill(127);
  function feed(count, rms = i => i%2 ? 0.006 : 0.011) {
    for (let i=0; i<count; i++) verifier.onFrame(frame, rms(i), 0.004);
  }
  return {mon:session.speakerMon, feed, matches, requests, pause(on) {paused=on;}};
}

test('wall forwards soft speech above its measured room floor for speaker verification', async () => {
  const f = monitor();
  f.feed(36);
  f.feed(12, () => 0);
  await f.mon.flush();
  assert.equal(f.requests.length, 1);
  assert.equal(f.requests[0].monitor_only, true);
  assert.equal(f.requests[0].client_id, 'wall');
  assert.equal(Buffer.from(f.requests[0].audio_pcm_b64, 'base64').length, 48 * 640);
  assert.deepEqual(f.matches, []);
  f.feed(29);
  await f.mon.flush();
  assert.equal(f.requests.length, 2, 'a no-speech result does not suppress the next sentence');
});

test('quiet room and steady hum do not become speaker samples', async () => {
  const f = monitor();
  f.feed(140, () => 0.0038);
  f.feed(180, () => 0.009);
  await f.mon.flush();
  assert.equal(f.requests.length, 0);
  f.feed(35);
  await f.mon.flush();
  assert.equal(f.requests.length, 1);
});

test('playback clears old input and revoked probes cannot update a new session', async () => {
  let release;
  const f = monitor(() => new Promise(resolve => { release = resolve; }));
  f.feed(16);
  f.pause(true);
  f.feed(120, () => 0.05);
  f.pause(false);
  f.feed(11);
  await f.mon.flush();
  assert.equal(f.requests.length, 0);
  f.feed(18);
  const a = f.mon.flush(), b = f.mon.flush();
  assert.equal(f.requests.length, 1);
  assert.equal(a,b);
  f.mon.stop();
  release({status:'household_voice_candidate'});
  await a;
  assert.deepEqual(f.matches, []);
});

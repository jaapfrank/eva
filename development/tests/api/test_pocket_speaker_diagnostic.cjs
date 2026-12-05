const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/immersive_stage_html.py'), 'utf8');
const start = source.indexOf('    function evaSecureVoiceUrl(');
const end = source.indexOf('    function startHybridContinuousVoiceSession(', start);
assert.ok(start >= 0 && end > start);

function fixture({ pocket = true, status = 200, match = null } = {}) {
  const elements = {
    'hud-speaker-pill': { hidden: true, textContent: '', title: '' },
    'eva-subtitle': { textContent: '', innerHTML: '' },
  };
  const timeouts = new Map();
  let nextTimer = 0;
  let requests = 0;
  const processor = { connect() {} };
  const ctx = {
    state: 'running',
    sampleRate: 48000,
    destination: {},
    createMediaStreamSource: () => ({ connect() {} }),
    createScriptProcessor: () => processor,
    createGain: () => ({ gain: {}, connect() {} }),
  };
  const sandbox = vm.createContext({
    $: id => elements[id],
    URL,
    window: { innerWidth: 375, isSecureContext: true,
      location: { href: 'http://eva.test:8765/?pocket=1' } },
    navigator: { mediaDevices: { getUserMedia: async () => ({ getAudioTracks: () => [] }) } },
    isPocketMode: pocket,
    evaClientId: 'fixture-client',
    liveCallSession: null,
    ttsSpeaking: false,
    stage: { household: { members: [{ voice_enrolled: true }] } },
    pauseWakeSentinelCapture: async () => {},
    markLocalInteraction() {}, stopSpeaking() {}, touchConversationActivity() {},
    startIdleSleepWatchdog() {}, syncLiveCallUi() {},
    ensureAudioCtx: () => ctx,
    startOpenAiOrCodexWebrtcSession: async () => {},
    setTimeout: fn => { timeouts.set(++nextTimer, fn); return nextTimer; },
    clearTimeout: id => { timeouts.delete(id); },
    floatTo16BitPcmB64: () => 'synthetic-fixture',
    fetch: async () => {
      requests++;
      return { ok: status === 200, status, json: async () => ({ match }) };
    },
  });
  vm.runInContext(source.slice(start, end), sandbox);
  return { sandbox, timeouts, processor, requests: () => requests, pill: elements['hud-speaker-pill'] };
}

test('HTTPS guidance preserves Pocket mode and path but strips fragments', () => {
  const { sandbox } = fixture();
  assert.equal(sandbox.evaSecureVoiceUrl(8766, 'http://eva.test:8765/view?pocket=1#test-code'),
    'https://eva.test:8766/view?pocket=1');
  assert.equal(sandbox.evaSecureVoiceUrl(443, 'http://[::1]:8765/?pocket=1'),
    'https://[::1]/?pocket=1');
});

test('missing browser PCM reports a diagnostic only on the current Pocket session', async () => {
  const { sandbox, timeouts, pill } = fixture();
  await sandbox.toggleRealtimeLiveCall();
  const timer = [...timeouts.values()][0];
  assert.ok(timer);
  timer();
  assert.match(pill.textContent, /Geen invoer/);
  const old = sandbox.liveCallSession;
  sandbox.liveCallSession = {};
  sandbox.showPocketSpeakerDiagnostic(old, 'check_failed', 401);
  assert.match(pill.textContent, /Geen invoer/);
});

test('an undersized utterance reports no sample rather than an unknown identity', async () => {
  const { sandbox, pill, requests } = fixture();
  await sandbox.toggleRealtimeLiveCall();
  sandbox.liveCallSession.flushBioVoiceCheck(true);
  assert.match(pill.textContent, /Geen bruikbaar stemfragment/);
  assert.equal(sandbox.liveCallSession.currentSpeakerMatch, undefined);
  assert.equal(requests(), 0);
});

for (const status of [401, 403, 502]) {
  test('failed speaker check reports status without installing any match: ' + status, async () => {
    const { sandbox, pill, processor, requests } = fixture({ status });
    await sandbox.toggleRealtimeLiveCall();
    const samples = new Float32Array(4096).fill(0.1);
    for (let frame = 0; frame < 6; frame++) {
      processor.onaudioprocess({ inputBuffer: { getChannelData: () => samples } });
    }
    await sandbox.liveCallSession.flushBioVoiceCheck(true);
    assert.equal(requests(), 1);
    assert.match(pill.textContent, status === 502 ? /niet gelukt/ : /niet toegestaan/);
    assert.equal(sandbox.liveCallSession.currentSpeakerMatch, undefined);
  });
}

test('a genuine unknown result continues to use the existing guest indicator', async () => {
  const { sandbox, pill, processor } = fixture({ match: { status: 'unknown_voice' } });
  await sandbox.toggleRealtimeLiveCall();
  const samples = new Float32Array(4096).fill(0.1);
  for (let frame = 0; frame < 6; frame++) {
    processor.onaudioprocess({ inputBuffer: { getChannelData: () => samples } });
  }
  await sandbox.liveCallSession.flushBioVoiceCheck(true);
  assert.match(pill.textContent, /Onbekende stem/);
  assert.equal(sandbox.liveCallSession.currentSpeakerMatch.status, 'unknown_voice');
});

test('a short unknown match displays a specific retry hint but does not permit private access', async () => {
  const { sandbox, pill, processor } = fixture({ match: { status: 'unknown_voice', voiced_frames: 25 } });
  await sandbox.toggleRealtimeLiveCall();
  const samples = new Float32Array(4096).fill(0.1);
  for (let frame = 0; frame < 6; frame++) {
    processor.onaudioprocess({ inputBuffer: { getChannelData: () => samples } });
  }
  await sandbox.liveCallSession.flushBioVoiceCheck(true);
  assert.match(pill.textContent, /spreek iets langer/);
  assert.match(pill.title, /privézaken afgeschermd/);
  assert.equal(sandbox.liveCallSession.currentSpeakerMatch.status, 'unknown_voice');
});

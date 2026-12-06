const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const assets = path.resolve(__dirname, '../../../src/eva/adapters/api/dashboard_static');
const worklet = fs.readFileSync(path.join(assets, 'vad-worklet.js'), 'utf8');
const sentinel = fs.readFileSync(path.join(assets, 'eva-voice.js'), 'utf8');

function newWorklet(sampleRate, onFrame) {
  let Processor;
  vm.runInNewContext(worklet, {
    sampleRate,
    AudioWorkletProcessor: class { constructor() { this.port = {postMessage: onFrame}; } },
    registerProcessor: (name, ctor) => { Processor = ctor; }
  });
  return new Processor();
}

function synth(rate, seconds, value) {
  return Float32Array.from({length: Math.round(rate * seconds)},
    (_, i) => value * Math.sin(i * 2 * Math.PI * 440 / rate));
}

function streamAudio(proc, pcm, block = 128) {
  for (let i = 0; i < pcm.length; i += block) proc.process([[pcm.subarray(i, i + block)]]);
}

for (const rate of [16000, 44100, 48000]) {
  test('worklet emits exactly 50 complete 20 ms frames per second at ' + rate, () => {
    const frames = [];
    const proc = newWorklet(rate, frame => frames.push(frame));
    streamAudio(proc, synth(rate, 1, 0.1));
    assert.equal(frames.length, 50);
    assert.ok(frames.every(frame => frame.pcm16.length === 320 && frame.rms > 0.06));
  });
}

function graphNode() {
  return { connect() {}, gain: {}, frequency: {} };
}

async function newSentinel(rate, fallback = false) {
  const events = [], window = {};
  const ctx = {
    sampleRate: rate,
    createMediaStreamSource: graphNode, createBiquadFilter: graphNode, createGain: graphNode,
    createScriptProcessor: graphNode,
    audioWorklet: fallback ? null : { async addModule() {} },
  };
  vm.runInNewContext(sentinel, {
    window, AudioWorkletNode: class { constructor() { this.port = {}; } connect() {} },
    btoa: binary => Buffer.from(binary, 'binary').toString('base64'),
  });
  const nodes = await window.createEvaWakeSentinel({
    ctx, stream: {}, onUtterance: (b64, sr) => events.push({pcm: Buffer.from(b64, 'base64'), sr}),
  });
  return {events, nodes};
}

for (const fallback of [false, true]) {
  test((fallback ? 'legacy' : 'worklet') + ' sentinel sends 16 kHz PCM and preserves the full voiced segment', async () => {
    const rate = 44100;
    const {events, nodes} = await newSentinel(rate, fallback);
    // 400 ms of lead-in, 400 ms of a voiced signal, then more than the 300 ms cutoff.
    const all = new Float32Array(rate * 2);
    all.set(synth(rate, 0.4, 0.15), Math.round(rate * 0.4));
    if (fallback) {
      for (let i = 0; i < all.length; i += 2048) {
        nodes.proc.onaudioprocess({ inputBuffer: { getChannelData: () => all.subarray(i, i+2048) } });
      }
    } else {
      const proc = newWorklet(rate, data => nodes.proc.port.onmessage({data}));
      streamAudio(proc, all);
    }
    assert.equal(events.length, 1);
    assert.equal(events[0].sr, 16000);
    // Exact 400ms pre-roll + 400ms speech + 300ms trailing silence.
    assert.equal(events[0].pcm.length, 17600 * 2);
    const waveform = events[0].pcm;
    const voicedSamples = Array.from({length: 6400}, (_, i) => waveform.readInt16LE((6400+i)*2));
    assert.ok(voicedSamples.filter(x => Math.abs(x) > 500).length > 5900);
  });
}

test('steady low-level noise does not request wake decoding', async () => {
  const rate = 48000;
  const {events, nodes} = await newSentinel(rate);
  const proc = newWorklet(rate, data => nodes.proc.port.onmessage({data}));
  streamAudio(proc, synth(rate, 15, 0.009));
  assert.deepEqual(events, []);
});

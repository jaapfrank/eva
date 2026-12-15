// Dedicated UniFi worker. Only public model assets enter here, never a microphone or URL from a message.
'use strict';
async function asset(name) {
  const response = await fetch('eva-wake-local.' + name, {mode: 'same-origin', credentials: 'omit'});
  if (!response.ok) throw new Error('wake asset unavailable');
  return response.arrayBuffer();
}

async function start() {
  const [code, weights] = await Promise.all([asset('wasm'), asset('bin')]);
  const {instance} = await WebAssembly.instantiate(code, {});
  const model = instance.exports;
  if (weights.byteLength !== model.model_bytes()) throw new Error('wake model size');
  new Uint8Array(model.memory.buffer, model.model_ptr(), weights.byteLength).set(new Uint8Array(weights));
  const input = new Int16Array(model.memory.buffer, model.input_ptr(), 20560);
  self.onmessage = ({data}) => {
    const {id, pcm} = data;
    let detected = false;
    if (pcm instanceof Int16Array && pcm.length >= 3200 && pcm.length <= input.length) {
      // A slow rise can put the first vowel at different positions within
      // the 80 ms pre-roll. Retry only uncertain windows, shifted by 40 ms.
      try {
        input.set(pcm);
        const score = model.score(pcm.length);
        detected = Number.isFinite(score) && score >= (pcm.length < 19000 ? 3.25 : 2.75);
        if (!detected && score > -4 && pcm.length >= 12800) {
          input.set(pcm.subarray(640));
          const shifted = model.score(pcm.length - 640);
          detected = Number.isFinite(shifted) && shifted >= 4;
        }
      } finally { input.fill(0); }
    }
    self.postMessage({id, detected});
  };
  self.postMessage({ready: true});
}
start().catch(() => self.postMessage({ready: false}));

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
  if (typeof model.detect !== 'function') throw new Error('wake detector version');
  if (weights.byteLength !== model.model_bytes()) throw new Error('wake model size');
  new Uint8Array(model.memory.buffer, model.model_ptr(), weights.byteLength).set(new Uint8Array(weights));
  const input = new Int16Array(model.memory.buffer, model.input_ptr(), 20560);
  function detect(pcm) {
    input.set(pcm);
    return model.detect(pcm.length) === 1;
  }
  self.onmessage = ({data}) => {
    const {id, pcm, offset = 0} = data;
    let detected = false;
    if (pcm instanceof Int16Array && Number.isInteger(offset) && offset >= 0 && offset <= 3200 && offset % 320 === 0 &&
        pcm.length - offset >= 3200 && pcm.length - offset <= input.length) {
      try {
        detected = detect(pcm.subarray(offset)) ||
          (offset > 0 && detect(pcm.subarray(0, input.length)));
      } finally { input.fill(0); pcm.fill(0); }
    }
    self.postMessage({id, detected});
  };
  self.postMessage({ready: true});
}
start().catch(() => self.postMessage({ready: false}));

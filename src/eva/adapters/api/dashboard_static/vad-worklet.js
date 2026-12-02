// Off-main-thread 16 kHz anti-aliased PCM16 + RMS frame emitter for Eva wake sentinel (#72).
class EvaVadWorkletProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._targetRate = 16000;
    this._frameSamples = 320; // 20 ms @ 16 kHz
    this._buf = new Int16Array(this._frameSamples);
    this._bufIdx = 0;
    this._sumSq = 0;
    this._ratio = Math.max(1, sampleRate / this._targetRate);
    this._acc = 0;
    this._accCount = 0;
  }

  process(inputs) {
    const input = inputs && inputs[0] && inputs[0][0];
    if (!input || !input.length) return true;
    const ratio = this._ratio;
    for (let i = 0; i < input.length; i++) {
      this._acc += input[i];
      this._accCount += 1;
      if (this._accCount >= ratio) {
        const s = Math.max(-1, Math.min(1, this._acc / this._accCount));
        this._acc = 0;
        this._accCount = 0;
        this._buf[this._bufIdx++] = s < 0 ? s * 32768 : s * 32767;
        this._sumSq += s * s;
        if (this._bufIdx >= this._frameSamples) {
          const rms = Math.sqrt(this._sumSq / this._frameSamples);
          const out = this._buf;
          this._buf = new Int16Array(this._frameSamples);
          this._bufIdx = 0;
          this._sumSq = 0;
          this.port.postMessage({ pcm16: out, rms }, [out.buffer]);
        }
      }
    }
    return true;
  }
}

registerProcessor('eva-vad-worklet', EvaVadWorkletProcessor);

// Shared browser wake-word AudioWorklet + adaptive noise-floor + 2.5s pre-roll ring buffer (#72).
(function () {
  // Browser SpeechRecognition can otherwise use a remote service, even before a wake.
  window.createEvaLocalSpeechRecognition = function () {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (typeof Recognition !== 'function') return null;
    try {
      const recognition = new Recognition();
      if (!('processLocally' in recognition)) return null;
      recognition.processLocally = true;
      return recognition.processLocally === true ? recognition : null;
    } catch (_e) { return null; }
  };

  function pcm16ChunksToBase64(chunks, totalSamples) {
    const merged = new Int16Array(totalSamples);
    let offset = 0;
    for (let i = 0; i < chunks.length; i++) {
      merged.set(chunks[i], offset);
      offset += chunks[i].length;
    }
    const bytes = new Uint8Array(merged.buffer);
    let bin = '';
    for (let i = 0; i < bytes.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(bin);
  }

  window.createEvaWakeSentinel = async function createEvaWakeSentinel(opts) {
    const ctx = opts.ctx;
    const stream = opts.stream;
    const workletUrl = opts.workletUrl || '/internal/v1/appliance/static/vad-worklet.js';
    const isPaused = opts.isPaused || (() => false);
    const onSpeechState = opts.onSpeechState || (() => {});
    const onUtterance = opts.onUtterance || (() => {});

    const src = ctx.createMediaStreamSource(stream);
    const filter = ctx.createBiquadFilter();
    filter.type = 'highpass';
    filter.frequency.value = 110;
    const zeroGain = ctx.createGain();
    zeroGain.gain.value = 0;

    // 20 ms frames @ 16 kHz (320 samples/frame):
    // - 300 ms end-of-speech cutoff (~15 silent frames; fast wake without splitting "Hey Eva")
    // - 2.5s max pre-roll ring buffer (keep last 400 ms pre-speech on utterance start, max 5s utterance)
    const PCM_RATE = 16000;
    const FRAME_MS = 20;
    const SILENCE_CUTOFF_MS = 300;
    const MAX_UTTERANCE_SAMPLES = 80000; // 5.0 s @ 16 kHz
    const MIN_UTTERANCE_SAMPLES = 4800;  // 0.30 s @ 16 kHz
    const PRE_ROLL_MAX_SAMPLES = 40000;  // 2.5 s circular ring buffer

    let inSpeech = false;
    let speechChunks = [];
    let speechSamples = 0;
    let speechActiveMs = 0;
    let silenceMs = 0;
    let noiseFloor = 0.008;
    const ring = [];
    let ringSamples = 0;

    function pushRing(pcm16) {
      ring.push(pcm16);
      ringSamples += pcm16.length;
      while (ringSamples > PRE_ROLL_MAX_SAMPLES && ring.length > 1) {
        ringSamples -= ring.shift().length;
      }
    }

    function takeRecentPreRoll(maxSamples) {
      const out = [];
      let total = 0;
      for (let i = ring.length - 1; i >= 0; i--) {
        const c = ring[i];
        if (total + c.length > maxSamples && out.length > 0) break;
        out.unshift(c);
        total += c.length;
      }
      return { chunks: out, total };
    }

    function clearRing() {
      ring.length = 0;
      ringSamples = 0;
    }

    function discardPausedAudio() {
      inSpeech = false;
      speechChunks = [];
      speechSamples = 0;
      speechActiveMs = 0;
      silenceMs = 0;
      clearRing();
    }

    function handleFrame(pcm16, rms, frameMs) {
      if (isPaused()) {
        discardPausedAudio();
        return;
      }
      if (!inSpeech) {
        // Track steady room hum slowly so fan/AC never false-triggers
        noiseFloor = noiseFloor * 0.985 + Math.min(rms, 0.06) * 0.015;
      }
      const threshold = Math.max(0.015, noiseFloor * 2.8);
      if (rms > threshold) {
        if (!inSpeech) {
          inSpeech = true;
          const pre = takeRecentPreRoll(6400); // 400 ms lead-in so first syllable never clips
          clearRing(); // A lead-in belongs to exactly one contiguous utterance.
          speechChunks = pre.chunks;
          speechSamples = pre.total;
          speechActiveMs = 0;
          silenceMs = 0;
          onSpeechState('speech');
        }
        silenceMs = 0;
        speechActiveMs += frameMs;
        speechChunks.push(pcm16);
        speechSamples += pcm16.length;
      } else if (inSpeech) {
        silenceMs += frameMs;
        speechChunks.push(pcm16);
        speechSamples += pcm16.length;
      } else {
        pushRing(pcm16);
      }

      if (inSpeech && (silenceMs >= SILENCE_CUTOFF_MS || speechSamples >= MAX_UTTERANCE_SAMPLES)) {
        const captured = speechChunks;
        const total = speechSamples;
        const activeMs = speechActiveMs;
        inSpeech = false;
        speechChunks = [];
        speechSamples = 0;
        speechActiveMs = 0;
        silenceMs = 0;
        if (total >= MIN_UTTERANCE_SAMPLES && activeMs >= 160) {
          onSpeechState('checking');
          onUtterance(pcm16ChunksToBase64(captured, total), PCM_RATE);
        } else {
          onSpeechState('idle');
        }
      }
    }

    let procNode = null;
    if (ctx.audioWorklet && typeof AudioWorkletNode !== 'undefined') {
      try {
        await ctx.audioWorklet.addModule(workletUrl);
        procNode = new AudioWorkletNode(ctx, 'eva-vad-worklet');
        procNode.port.onmessage = (ev) => {
          const d = ev.data;
          if (d && d.pcm16) handleFrame(d.pcm16, d.rms || 0, FRAME_MS);
        };
      } catch (_workletErr) {
        procNode = null;
      }
    }

    if (!procNode) {
      // Safe fallback for older WebViews lacking AudioWorklet
      const sourceRate = ctx.sampleRate || PCM_RATE;
      const sp = ctx.createScriptProcessor(2048, 1, 1);
      const frameSamples = PCM_RATE * FRAME_MS / 1000;
      let frame = new Int16Array(frameSamples), count = 0, sumSq = 0;
      let windowLeft = sourceRate, weighted = 0;
      sp.onaudioprocess = (ev) => {
        if (isPaused()) {
          discardPausedAudio();
          count = 0;
          sumSq = 0;
          windowLeft = sourceRate;
          weighted = 0;
          return;
        }
        for (const value of ev.inputBuffer.getChannelData(0)) {
          let remaining = PCM_RATE;
          while (remaining > 0) {
            const weight = Math.min(remaining, windowLeft);
            weighted += value * weight;
            windowLeft -= weight;
            remaining -= weight;
            if (windowLeft > 0) continue;
            const s = Math.max(-1, Math.min(1, weighted / sourceRate));
            weighted = 0;
            windowLeft = sourceRate;
            frame[count++] = s < 0 ? s * 32768 : s * 32767;
            sumSq += s * s;
            if (count === frameSamples) {
              handleFrame(frame, Math.sqrt(sumSq / frameSamples), FRAME_MS);
              frame = new Int16Array(frameSamples);
              count = 0;
              sumSq = 0;
            }
          }
        }
      };
      procNode = sp;
    }

    src.connect(filter);
    filter.connect(procNode);
    procNode.connect(zeroGain);
    zeroGain.connect(ctx.destination);
    return { src, filter, proc: procNode, zeroGain };
  };

  // Capture user speech seamlessly while WebRTC connects after "Hey Eva" (~1.7s) so the user never has to pause.
  window.createEvaPostWakeCapture = function createEvaPostWakeCapture(stream) {
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC || !stream) return null;
      const ctx = new AC();
      const src = ctx.createMediaStreamSource(stream);
      const sp = ctx.createScriptProcessor(2048, 1, 1);
      const zeroGain = ctx.createGain();
      zeroGain.gain.value = 0;
      const PCM_RATE = 16000;
      const sourceRate = ctx.sampleRate || PCM_RATE;
      const chunks = [];
      let totalSamples = 0;
      let activeFrames = 0;
      let stopped = false;
      let windowLeft = sourceRate;
      let weighted = 0;
      let frame = new Int16Array(320);
      let count = 0;
      let sumSq = 0;

      sp.onaudioprocess = (ev) => {
        if (stopped || totalSamples >= 96000) return;
        for (const value of ev.inputBuffer.getChannelData(0)) {
          let remaining = PCM_RATE;
          while (remaining > 0) {
            const weight = Math.min(remaining, windowLeft);
            weighted += value * weight;
            windowLeft -= weight;
            remaining -= weight;
            if (windowLeft > 0) continue;
            const s = Math.max(-1, Math.min(1, weighted / sourceRate));
            weighted = 0;
            windowLeft = sourceRate;
            frame[count++] = s < 0 ? s * 32768 : s * 32767;
            sumSq += s * s;
            if (count === 320) {
              if (Math.sqrt(sumSq / 320) > 0.016) activeFrames++;
              chunks.push(frame);
              totalSamples += 320;
              frame = new Int16Array(320);
              count = 0;
              sumSq = 0;
            }
          }
        }
      };

      src.connect(sp);
      sp.connect(zeroGain);
      zeroGain.connect(ctx.destination);

      return {
        finish() {
          if (stopped) return null;
          stopped = true;
          try { sp.onaudioprocess = null; } catch (_e) {}
          try { sp.disconnect(); } catch (_e) {}
          try { src.disconnect(); } catch (_e) {}
          try { zeroGain.disconnect(); } catch (_e) {}
          try { ctx.close(); } catch (_e) {}
          if (activeFrames < 9 || totalSamples < 4800) return null;
          return { pcmB64: pcm16ChunksToBase64(chunks, totalSamples), sampleRate: PCM_RATE };
        },
        abort() {
          if (stopped) return;
          stopped = true;
          try { sp.onaudioprocess = null; } catch (_e) {}
          try { sp.disconnect(); } catch (_e) {}
          try { src.disconnect(); } catch (_e) {}
          try { zeroGain.disconnect(); } catch (_e) {}
          try { ctx.close(); } catch (_e) {}
        }
      };
    } catch (_e) {
      return null;
    }
  };

  window.flushEvaPostWakeCapture = function flushEvaPostWakeCapture(cap, onText, clientId) {
    if (!cap) return false;
    const rec = cap.finish();
    if (!rec || !rec.pcmB64) return false;
    fetch('/internal/v1/appliance/living/transcribe', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ audio_pcm_b64: rec.pcmB64, client_id: clientId || '' })
    }).then((r) => r.json()).then((d) => {
      const txt = String((d && (d.transcript || d.text)) || '').trim();
      if (txt.length >= 2) onText(txt);
    }).catch(() => {});
    return true;
  };

  // Continuously verify who is speaking on the shared wall mic during a live call (paused while Eva speaks).
  window.createEvaLiveSpeakerMonitor = function createEvaLiveSpeakerMonitor(stream, opts) {
    let ctx = null;
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC || !stream) return null;
      const cfg = opts || {};
      ctx = new AC();
      const src = ctx.createMediaStreamSource(stream);
      const sp = ctx.createScriptProcessor(2048, 1, 1);
      const zeroGain = ctx.createGain();
      zeroGain.gain.value = 0;
      const PCM_RATE = 16000;
      const sourceRate = ctx.sampleRate || PCM_RATE;
      let chunks = [];
      let totalSamples = 0;
      let activeFrames = 0;
      let silenceFrames = 0;
      let stopped = false;
      let inFlight = false;
      let activeAbort = null;
      let lastSentAt = 0;
      let windowLeft = sourceRate;
      let weighted = 0;
      let frame = new Int16Array(320);
      let count = 0;
      let sumSq = 0;

      const flush = (force) => {
        const minSamples = force ? 6800 : 12000;
        if (stopped || inFlight || totalSamples < minSamples || activeFrames < 8) {
          if (!force && silenceFrames >= 16) {
            chunks = []; totalSamples = 0; activeFrames = 0;
          }
          return;
        }
        if (!force && Date.now() - lastSentAt < 2500) return;
        const b64 = pcm16ChunksToBase64(chunks, totalSamples);
        chunks = []; totalSamples = 0; activeFrames = 0; silenceFrames = 0;
        inFlight = true;
        lastSentAt = Date.now();
        const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
        activeAbort = ctrl;
        fetch('/internal/v1/appliance/living/voice-check', {
          method: 'POST',
          credentials: 'same-origin',
          signal: ctrl ? ctrl.signal : undefined,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ audio_pcm_b64: b64, client_id: cfg.clientId || '' })
        }).then((r) => (r.ok ? r.json() : null)).then((d) => {
          if (!stopped && d && d.match && typeof cfg.onMatch === 'function') cfg.onMatch(d.match);
        }).catch(() => {}).finally(() => {
          if (activeAbort === ctrl) activeAbort = null;
          inFlight = false;
        });
      };

      sp.onaudioprocess = (ev) => {
        if (stopped) return;
        if (typeof cfg.isPaused === 'function' && cfg.isPaused()) {
          chunks = []; totalSamples = 0; activeFrames = 0; silenceFrames = 0;
          count = 0; sumSq = 0; windowLeft = sourceRate; weighted = 0;
          return;
        }
        for (const value of ev.inputBuffer.getChannelData(0)) {
          let remaining = PCM_RATE;
          while (remaining > 0) {
            const weight = Math.min(remaining, windowLeft);
            weighted += value * weight;
            windowLeft -= weight;
            remaining -= weight;
            if (windowLeft > 0) continue;
            const s = Math.max(-1, Math.min(1, weighted / sourceRate));
            weighted = 0;
            windowLeft = sourceRate;
            frame[count++] = s < 0 ? s * 32768 : s * 32767;
            sumSq += s * s;
            if (count === 320) {
              const rms = Math.sqrt(sumSq / 320);
              if (rms > 0.015) {
                activeFrames++;
                silenceFrames = 0;
                if (totalSamples < 40000) { chunks.push(frame); totalSamples += 320; }
              } else if (totalSamples > 0) {
                silenceFrames++;
                if (totalSamples < 40000) { chunks.push(frame); totalSamples += 320; }
              }
              frame = new Int16Array(320);
              count = 0;
              sumSq = 0;
              if (totalSamples >= 12000 && (silenceFrames >= 10 || totalSamples >= 24000)) {
                flush(false);
              }
            }
          }
        }
      };

      src.connect(sp);
      sp.connect(zeroGain);
      zeroGain.connect(ctx.destination);
      return {
        flush() { flush(true); },
        stop() {
          if (stopped) return;
          stopped = true;
          if (activeAbort) { try { activeAbort.abort(); } catch (_e) {} activeAbort = null; }
          try { sp.onaudioprocess = null; } catch (_e) {}
          try { sp.disconnect(); } catch (_e) {}
          try { src.disconnect(); } catch (_e) {}
          try { zeroGain.disconnect(); } catch (_e) {}
          try { ctx.close(); } catch (_e) {}
        }
      };
    } catch (_e) {
      if (ctx) { try { ctx.close(); } catch (_c) {} }
      return null;
    }
  };

  // Match loudness between WebRTC live speech (~-21 LUFS) and mastered TTS MP3s (~-14 LUFS).
  window.applyEvaSpeechVolume = function applyEvaSpeechVolume(audioEl, mode) {
    if (!audioEl) return;
    try {
      audioEl.volume = (mode === 'tts') ? 0.68 : 1.0;
    } catch (_e) {}
  };
})();

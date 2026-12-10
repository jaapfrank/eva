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
    let ownsCtx = false;
    let clonedStream = null;
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC || !stream) return null;
      const cfg = opts || {};
      if (cfg.ctx) {
        ctx = cfg.ctx;
      } else {
        ctx = new AC();
        ownsCtx = true;
      }
      let captureStream = stream;
      if (cfg.cloneTrack) {
        const rawTrack = stream.getAudioTracks && stream.getAudioTracks()[0];
        if (rawTrack && typeof rawTrack.clone === 'function') {
          clonedStream = new MediaStream([rawTrack.clone()]);
          captureStream = clonedStream;
        }
      }
      const src = ctx.createMediaStreamSource(captureStream);
      const sp = ctx.createScriptProcessor(2048, 1, 1);
      const zeroGain = ctx.createGain();
      zeroGain.gain.value = 0;
      const PCM_RATE = 16000;
      const sourceRate = ctx.sampleRate || PCM_RATE;
      const minIntervalMs = typeof cfg.minIntervalMs === 'number' ? cfg.minIntervalMs : 2500;
      let chunks = [];
      let totalSamples = 0;
      let activeFrames = 0;
      let silenceFrames = 0;
      let noiseFloor = 0.006;
      let ambientSuppressFloor = 0;
      let ambientSuppressUntilMs = 0;
      let burstPeakRms = 0;
      let hpPrev = 0;
      let hpOut = 0;
      let stopped = false;
      let inFlight = false;
      let pendingPromise = null;
      let activeAbort = null;
      let lastSentAt = 0;
      let windowLeft = sourceRate;
      let weighted = 0;
      let frame = new Int16Array(320);
      let count = 0;
      let sumSq = 0;
      let hpSumSq = 0;

      const flush = (force) => {
        const paused = typeof cfg.isPaused === 'function' && cfg.isPaused();
        const allowCheck = typeof cfg.shouldCheck !== 'function' || cfg.shouldCheck();
        if (stopped || !allowCheck) return null;
        if (inFlight) return pendingPromise;
        const minSamples = force ? 6800 : 14400;
        const minActiveFrames = force ? 5 : 16;
        if (totalSamples < minSamples || activeFrames < minActiveFrames) {
          if (force && !paused && Date.now() - lastSentAt > 2200 && typeof cfg.onNoSample === 'function') {
            cfg.onNoSample();
          }
          if (!force && silenceFrames >= 16) {
            chunks = []; totalSamples = 0; activeFrames = 0; silenceFrames = 0; burstPeakRms = 0;
          }
          return pendingPromise;
        }
        if (!force && Date.now() - lastSentAt < minIntervalMs) return pendingPromise;
        const b64 = pcm16ChunksToBase64(chunks, totalSamples);
        const sentPeakRms = burstPeakRms;
        const prevLastSentAt = lastSentAt;
        chunks = []; totalSamples = 0; activeFrames = 0; silenceFrames = 0; burstPeakRms = 0;
        inFlight = true;
        lastSentAt = Date.now();
        const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
        activeAbort = ctrl;
        const reqPromise = fetch('/internal/v1/appliance/living/voice-check', {
          method: 'POST',
          credentials: 'same-origin',
          signal: ctrl ? ctrl.signal : undefined,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ audio_pcm_b64: b64, client_id: cfg.clientId || '' })
        }).then(async (r) => {
          if (stopped) return;
          if (!r.ok) {
            if (typeof cfg.onCheckError === 'function') cfg.onCheckError('check_failed', r.status);
            return;
          }
          const d = await r.json().catch(() => null);
          if (stopped) return;
          if (!d || !d.match) {
            if (typeof cfg.onCheckError === 'function') cfg.onCheckError('check_failed', 0);
            return;
          }
          if (d.match.status === 'no_speech') {
            // Ambient household sound (cough, footsteps, coffee machine): briefly suppress steady hum
            // at this level (capped at 0.055 and auto-expiring after 4.5s — never latches onto speech!)
            // and restore lastSentAt so Pocket utterance-end diagnostics remain accurate.
            lastSentAt = prevLastSentAt;
            if (sentPeakRms > 0) {
              ambientSuppressFloor = Math.min(0.055, sentPeakRms * 1.15);
              ambientSuppressUntilMs = Date.now() + 4500;
            }
            return;
          }
          ambientSuppressFloor = 0;
          ambientSuppressUntilMs = 0;
          if (typeof cfg.onMatch === 'function') cfg.onMatch(d.match);
        }).catch(() => {
          if (!stopped && typeof cfg.onCheckError === 'function') cfg.onCheckError('check_failed', 0);
        }).finally(() => {
          if (activeAbort === ctrl) activeAbort = null;
          inFlight = false;
          if (pendingPromise === reqPromise) pendingPromise = null;
        });
        pendingPromise = reqPromise;
        return reqPromise;
      };

      sp.onaudioprocess = (ev) => {
        if (stopped) return;
        if (typeof cfg.onAudioFrame === 'function') cfg.onAudioFrame();
        const inp = ev.inputBuffer.getChannelData(0);
        if (typeof cfg.onRms === 'function') {
          let bufSq = 0;
          for (let i = 0; i < inp.length; i += 4) bufSq += inp[i] * inp[i];
          cfg.onRms(Math.sqrt(bufSq / Math.max(1, inp.length / 4)));
        }
        const needPcmCb = typeof cfg.onPcm16Chunk === 'function' && (typeof cfg.hasPcmConsumer !== 'function' || cfg.hasPcmConsumer());
        const paused = typeof cfg.isPaused === 'function' && cfg.isPaused();
        const allowCheck = typeof cfg.shouldCheck !== 'function' || cfg.shouldCheck();
        if ((paused || !allowCheck) && !needPcmCb) {
          chunks = []; totalSamples = 0; activeFrames = 0; silenceFrames = 0; burstPeakRms = 0;
          count = 0; sumSq = 0; hpSumSq = 0; hpPrev = 0; hpOut = 0; windowLeft = sourceRate; weighted = 0;
          return;
        }
        for (const value of inp) {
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
            // 1-pole ~115 Hz high-pass on the gate meter suppresses footsteps/rumble without altering raw PCM.
            hpOut = 0.957 * (hpOut + s - hpPrev);
            hpPrev = s;
            frame[count++] = s < 0 ? s * 32768 : s * 32767;
            sumSq += s * s;
            hpSumSq += hpOut * hpOut;
            if (count === 320) {
              const rms = Math.sqrt(sumSq / 320);
              const gateRms = Math.sqrt(hpSumSq / 320);
              if (needPcmCb) cfg.onPcm16Chunk(frame, rms);
              if (!paused && allowCheck) {
                const suppress = Date.now() < ambientSuppressUntilMs ? ambientSuppressFloor : 0;
                const threshold = Math.max(0.018, noiseFloor * 2.2, suppress);
                if (gateRms > threshold) {
                  activeFrames++;
                  silenceFrames = 0;
                  if (gateRms > burstPeakRms) burstPeakRms = gateRms;
                  if (totalSamples < 40000) { chunks.push(frame); totalSamples += 320; }
                } else {
                  // Only track quiet room floor below 0.025 so sustained speech can never latch noiseFloor upward.
                  if (gateRms <= 0.025) {
                    noiseFloor = noiseFloor * 0.985 + gateRms * 0.015;
                  }
                  if (totalSamples > 0) {
                    silenceFrames++;
                    if (totalSamples < 40000) { chunks.push(frame); totalSamples += 320; }
                  }
                }
              } else {
                chunks = []; totalSamples = 0; activeFrames = 0; silenceFrames = 0; burstPeakRms = 0;
              }
              frame = new Int16Array(320);
              count = 0;
              sumSq = 0;
              hpSumSq = 0;
              if (!paused && allowCheck && totalSamples >= 14400 && (silenceFrames >= 12 || totalSamples >= 28800)) {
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
        flush(force) { return flush(force !== false); },
        getPendingPromise() { return pendingPromise; },
        stop() {
          if (stopped) return;
          stopped = true;
          if (activeAbort) { try { activeAbort.abort(); } catch (_e) {} activeAbort = null; }
          try { sp.onaudioprocess = null; } catch (_e) {}
          try { sp.disconnect(); } catch (_e) {}
          try { src.disconnect(); } catch (_e) {}
          try { zeroGain.disconnect(); } catch (_e) {}
          if (clonedStream) {
            try { clonedStream.getTracks().forEach((t) => t.stop()); } catch (_e) {}
            clonedStream = null;
          }
          if (ownsCtx) { try { ctx.close(); } catch (_e) {} }
        }
      };
    } catch (_e) {
      if (clonedStream) { try { clonedStream.getTracks().forEach((t) => t.stop()); } catch (_c) {} }
      if (ownsCtx && ctx) { try { ctx.close(); } catch (_c) {} }
      return null;
    }
  };

  // Keep speech loudness uniform and clear across /wand, 3D Stage, TTS and WebRTC.
  // OpenAI Realtime WebRTC PCM is mastered ~6-8 dB quieter than neural TTS; route the incoming
  // WebRTC stream through a soft-limited Web Audio chain into a MediaStreamDestination assigned
  // back to audioEl.srcObject so native audioEl.muted / audioEl.volume / play() stay 100% authoritative.
  const WEBRTC_VOCAL_BOOST_GAIN = 2.35; // +7.4 dB clean vocal presence boost matching neural TTS loudness
  let sharedWebRtcBoostCtx = null;

  function cleanupEvaBoostGraph(audioEl) {
    const g = audioEl && audioEl._evaBoostGraph;
    if (!g) return;
    audioEl._evaBoostGraph = null;
    try { if (g.track && g.onEnded) g.track.removeEventListener('ended', g.onEnded); } catch (_e) {}
    try {
      if (g.unlock && typeof document !== 'undefined' && typeof document.removeEventListener === 'function') {
        document.removeEventListener('pointerdown', g.unlock);
      }
    } catch (_e) {}
    try { if (g.src) g.src.disconnect(); } catch (_e) {}
    try { if (g.gain) g.gain.disconnect(); } catch (_e) {}
    try { if (g.comp) g.comp.disconnect(); } catch (_e) {}
    try { if (g.dest && g.dest.stream && g.dest.stream.getTracks) g.dest.stream.getTracks().forEach((t) => t.stop()); } catch (_e) {}
    try {
      if (g.sinkEl) {
        g.sinkEl.pause();
        g.sinkEl.srcObject = null;
      }
    } catch (_e) {}
  }

  window.setEvaSpeechMuted = function setEvaSpeechMuted(audioEl, muted) {
    if (!audioEl) return;
    try { audioEl.muted = Boolean(muted); } catch (_e) {}
  };

  window.applyEvaSpeechVolume = function applyEvaSpeechVolume(audioEl, mode) {
    if (!audioEl) return;
    try {
      audioEl.volume = 1.0;
    } catch (_e) {}
    if (mode !== 'webrtc') {
      cleanupEvaBoostGraph(audioEl);
      return;
    }
    const rawStream = audioEl.srcObject;
    const tracks = rawStream && typeof rawStream.getAudioTracks === 'function' ? rawStream.getAudioTracks() : [];
    if (!rawStream || !tracks.length) {
      cleanupEvaBoostGraph(audioEl);
      return;
    }
    const existing = audioEl._evaBoostGraph;
    if (existing && (existing.rawStream === rawStream || existing.outStream === rawStream)) {
      if (sharedWebRtcBoostCtx && sharedWebRtcBoostCtx.state === 'suspended' && typeof sharedWebRtcBoostCtx.resume === 'function') {
        sharedWebRtcBoostCtx.resume().catch(() => {});
      }
      return;
    }
    cleanupEvaBoostGraph(audioEl);
    const AC = window.AudioContext || window.webkitAudioContext;
    if (typeof AC !== 'function') return;
    try {
      if (!sharedWebRtcBoostCtx || sharedWebRtcBoostCtx.state === 'closed') {
        sharedWebRtcBoostCtx = new AC();
      }
      const ctx = sharedWebRtcBoostCtx;
      if (
        typeof ctx.createMediaStreamSource !== 'function'
        || typeof ctx.createGain !== 'function'
        || typeof ctx.createMediaStreamDestination !== 'function'
      ) {
        return;
      }
      const src = ctx.createMediaStreamSource(rawStream);
      const gain = ctx.createGain();
      gain.gain.value = WEBRTC_VOCAL_BOOST_GAIN;
      const dest = ctx.createMediaStreamDestination();
      let lastNode = gain;
      src.connect(gain);
      let comp = null;
      if (typeof ctx.createDynamicsCompressor === 'function') {
        comp = ctx.createDynamicsCompressor();
        comp.threshold.value = -8;
        comp.knee.value = 8;
        comp.ratio.value = 12;
        comp.attack.value = 0.003;
        comp.release.value = 0.1;
        gain.connect(comp);
        lastNode = comp;
      }
      lastNode.connect(dest);
      const outStream = dest.stream;
      const track = tracks[0];
      const onEnded = () => {
        if (audioEl._evaBoostGraph && audioEl._evaBoostGraph.rawStream === rawStream) cleanupEvaBoostGraph(audioEl);
      };
      try { if (track && typeof track.addEventListener === 'function') track.addEventListener('ended', onEnded, { once: true }); } catch (_e) {}
      const graph = { rawStream, outStream, src, gain, comp, dest, sinkEl: null, track, onEnded, unlock: null };
      audioEl._evaBoostGraph = graph;

      const swapToBoosted = () => {
        if (audioEl._evaBoostGraph !== graph || ctx.state !== 'running') return;
        if (audioEl.srcObject !== rawStream && audioEl.srcObject !== outStream) return;
        // Hidden muted sink forces Chromium to keep pumping remote WebRTC packets into MediaStreamAudioSourceNode (crbug/933677).
        if (!graph.sinkEl && typeof document !== 'undefined' && typeof document.createElement === 'function') {
          try {
            const sink = document.createElement('audio');
            sink.muted = true;
            sink.autoplay = true;
            sink.playsInline = true;
            sink.srcObject = rawStream;
            if (typeof sink.play === 'function') sink.play().catch(() => {});
            graph.sinkEl = sink;
          } catch (_s) {}
        }
        if (audioEl.srcObject !== outStream) {
          audioEl.srcObject = outStream;
          if (typeof audioEl.play === 'function') audioEl.play().catch(() => {});
        }
      };

      if (ctx.state === 'running') {
        swapToBoosted();
      } else if (typeof ctx.resume === 'function') {
        ctx.resume().then(swapToBoosted).catch(() => {});
        if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
          const unlock = () => {
            graph.unlock = null;
            if (audioEl._evaBoostGraph !== graph) return;
            if (ctx.state !== 'running') ctx.resume().then(swapToBoosted).catch(() => {});
            else swapToBoosted();
          };
          graph.unlock = unlock;
          document.addEventListener('pointerdown', unlock, { once: true });
        }
      }
    } catch (_e) {
      cleanupEvaBoostGraph(audioEl);
      try { audioEl.volume = 1.0; } catch (_v) {}
    }
  };

  // One shared screen client_id across /wand and 3D Stage so switching views stays one logical screen;
  // Pocket phones keep an isolated pocket_* client_id.
  window.getEvaVoiceClientId = function getEvaVoiceClientId(mode) {
    const isPocket = mode === 'pocket';
    const key = isPocket ? 'eva_pocket_client_id' : 'eva_display_client_id';
    const prefix = isPocket ? 'pocket' : 'display';
    try {
      const existing = sessionStorage.getItem(key);
      if (existing && existing.startsWith(prefix + '_')) return existing;
      const fresh = `${prefix}_${Math.random().toString(36).slice(2, 10)}${Date.now().toString(36).slice(-4)}`;
      sessionStorage.setItem(key, fresh);
      return fresh;
    } catch (_e) {
      return `${prefix}_${Math.random().toString(36).slice(2, 10)}`;
    }
  };

  // Shared WebRTC ICE gathering + SDP negotiation against Eva's single realtime endpoint.
  window.evaNegotiateWebrtcOffer = async function evaNegotiateWebrtcOffer(pc, opts) {
    const cfg = opts || {};
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    if (pc.iceGatheringState !== 'complete') {
      const srflxDelayMs = typeof cfg.srflxDelayMs === 'number' ? cfg.srflxDelayMs : 60;
      const hostDelayMs = typeof cfg.hostDelayMs === 'number' ? cfg.hostDelayMs : 450;
      const maxWaitMs = typeof cfg.maxWaitMs === 'number' ? cfg.maxWaitMs : 1100;
      const sig = cfg.signal;
      if (sig && sig.aborted) {
        const abortErr = new Error('Aborted');
        abortErr.name = 'AbortError';
        throw abortErr;
      }
      await new Promise((resolve, reject) => {
        let done = false;
        let hostTmr = null;
        let srflxTmr = null;
        const cleanup = () => {
          clearTimeout(hardTmr);
          if (hostTmr) clearTimeout(hostTmr);
          if (srflxTmr) clearTimeout(srflxTmr);
          pc.removeEventListener('icegatheringstatechange', onGather);
          pc.removeEventListener('icecandidate', onCand);
          if (sig && typeof sig.removeEventListener === 'function') sig.removeEventListener('abort', onAbort);
        };
        const finish = () => {
          if (done) return;
          done = true;
          cleanup();
          resolve();
        };
        const onAbort = () => {
          if (done) return;
          done = true;
          cleanup();
          const abortErr = new Error('Aborted');
          abortErr.name = 'AbortError';
          reject(abortErr);
        };
        const onGather = () => { if (pc.iceGatheringState === 'complete') finish(); };
        const onCand = (ev) => {
          if (!ev.candidate) { finish(); return; }
          const c = ev.candidate.candidate || '';
          if (c.indexOf('typ srflx') !== -1) {
            if (srflxDelayMs <= 0) finish();
            else if (!srflxTmr) srflxTmr = setTimeout(finish, srflxDelayMs);
          } else if (c && !hostTmr) {
            hostTmr = setTimeout(finish, hostDelayMs);
          }
        };
        const hardTmr = setTimeout(finish, maxWaitMs);
        pc.addEventListener('icegatheringstatechange', onGather);
        pc.addEventListener('icecandidate', onCand);
        if (sig && typeof sig.addEventListener === 'function') sig.addEventListener('abort', onAbort, { once: true });
      });
    }
    const payload = {
      offer_sdp: (pc.localDescription && pc.localDescription.sdp) || offer.sdp,
      client_id: cfg.clientId || '',
      for_live_call: cfg.forLiveCall !== false
    };
    if (cfg.model) payload.model = cfg.model;
    if (cfg.voice) payload.voice = cfg.voice;
    const endpoint = cfg.endpoint || '/internal/v1/appliance/living/realtime/webrtc';
    const reqInit = {
      method: 'POST',
      credentials: 'same-origin',
      signal: cfg.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    };
    let res;
    try {
      res = await fetch(endpoint, reqInit);
    } catch (netErr) {
      if ((cfg.signal && cfg.signal.aborted) || (netErr && netErr.name === 'AbortError')) throw netErr;
      // Retry once on transient stale keep-alive / Wi-Fi socket reset ("Failed to fetch")
      await new Promise((r) => setTimeout(r, 180));
      if (cfg.signal && cfg.signal.aborted) throw netErr;
      res = await fetch(endpoint, reqInit);
    }
    const data = await res.json().catch(() => ({}));
    return { ok: Boolean(res.ok && data && data.answer_sdp), status: res.status, data };
  };

  window.evaStopRealtimeSession = function evaStopRealtimeSession(sessionId, useBeacon, fetchImpl) {
    if (!sessionId) return;
    const body = JSON.stringify({ session_id: sessionId });
    if (useBeacon && typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
      try {
        if (navigator.sendBeacon(
          '/internal/v1/appliance/living/realtime/stop',
          new Blob([body], { type: 'application/json' })
        )) {
          return;
        }
      } catch (_e) {}
    }
    const doFetch = typeof fetchImpl === 'function' ? fetchImpl : fetch;
    doFetch('/internal/v1/appliance/living/realtime/stop', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body,
      keepalive: true
    }).catch(() => {});
  };

  window.evaSendSpeakerContextNote = function evaSendSpeakerContextNote(dc, protocol, noteText, ws) {
    if (!noteText) return false;
    if (dc && dc.readyState === 'open') {
      if (protocol === 'codex_v3') {
        dc.send(JSON.stringify({
          type: 'session.context.append',
          channel: 'commentary',
          content: [{ type: 'input_text', text: noteText }]
        }));
      } else {
        dc.send(JSON.stringify({
          type: 'conversation.item.create',
          item: { type: 'message', role: 'user', content: [{ type: 'input_text', text: noteText }] }
        }));
      }
      return true;
    }
    if (ws && typeof WebSocket !== 'undefined' && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'text', text: noteText }));
      return true;
    }
    return false;
  };

  // Same-origin cross-frame voice bridge so switching between /wand and 3D overlay controls
  // the single active parent voice session instead of opening a second WebRTC call.
  window.createEvaVoicePeerBridge = function createEvaVoicePeerBridge(opts) {
    const cfg = opts || {};
    const CHANNEL = 'eva_voice_bridge_v1';
    const isEmbedded = Boolean(cfg.embedded && window.parent && window.parent !== window);
    const targetOrigin = (window.location && window.location.origin) || '';
    const postSafe = (win, payload) => {
      if (!win || !targetOrigin || targetOrigin === 'null') return false;
      try {
        win.postMessage(Object.assign({ channel: CHANNEL }, payload), targetOrigin);
        return true;
      } catch (_e) {
        return false;
      }
    };
    const pushState = (overrideState) => {
      if (isEmbedded) return false;
      const ifr = typeof cfg.getIframe === 'function' ? cfg.getIframe() : null;
      const childWin = ifr && ifr.contentWindow;
      if (!childWin) return false;
      const st = overrideState || (typeof cfg.getState === 'function' ? cfg.getState() : null) || {};
      return postSafe(childWin, {
        type: 'state',
        active: Boolean(st.active),
        statusText: String(st.statusText || ''),
        speakerText: String(st.speakerText || ''),
        speakerTitle: String(st.speakerTitle || '')
      });
    };
    const onMessage = (ev) => {
      if (!targetOrigin || targetOrigin === 'null') return;
      if (!ev || ev.origin !== targetOrigin || !ev.data || ev.data.channel !== CHANNEL) return;
      if (isEmbedded) {
        if (ev.source !== window.parent) return;
        if (ev.data.type === 'state' && typeof cfg.onState === 'function') {
          cfg.onState({
            active: Boolean(ev.data.active),
            statusText: String(ev.data.statusText || ''),
            speakerText: String(ev.data.speakerText || ''),
            speakerTitle: String(ev.data.speakerTitle || '')
          });
        }
        return;
      }
      const ifr = typeof cfg.getIframe === 'function' ? cfg.getIframe() : null;
      if (!ifr || !ifr.contentWindow || ev.source !== ifr.contentWindow) return;
      if (ev.data.type === 'query') {
        pushState();
      } else if (ev.data.type === 'toggle' && typeof cfg.onToggle === 'function') {
        cfg.onToggle();
      } else if (ev.data.type === 'stop' && typeof cfg.onStop === 'function') {
        cfg.onStop();
      }
    };
    window.addEventListener('message', onMessage);
    if (isEmbedded) {
      postSafe(window.parent, { type: 'query' });
    }
    return {
      isEmbedded,
      pushState,
      requestToggle() { return isEmbedded && postSafe(window.parent, { type: 'toggle' }); },
      requestStop() { return isEmbedded && postSafe(window.parent, { type: 'stop' }); },
      query() { return isEmbedded && postSafe(window.parent, { type: 'query' }); },
      destroy() { window.removeEventListener('message', onMessage); }
    };
  };
})();

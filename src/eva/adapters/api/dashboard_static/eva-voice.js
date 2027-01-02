// Shared browser wake-word AudioWorklet + adaptive noise-floor + 2.5s pre-roll ring buffer (#72).
(function () {
  // AudioRecord feeds a synthetic Web Audio track. It never passes through
  // Chromium's microphone processing, so use WebRTC AEC3 before that sender.
  function nativeAec(ctx,enqueue,onError,stats){
    const tap=ctx.createAnalyser();
    const worker=new Worker('/internal/v1/appliance/static/eva-webrtc-aec3.js');
    tap.fftSize=8192;
    const history=new Float32Array(tap.fftSize);
    const step=ctx.sampleRate/16000;
    let ready=false, closed=false, pending=0, timer, resolve;
    const loaded=new Promise(done=>{resolve=done;});
    timer=setTimeout(fail,6000);
    function close(){
      closed=true;
      clearTimeout(timer);
      resolve(false);
      worker.terminate();
      tap.disconnect();
    }
    function fail(){
      if (closed) return;
      close(); onError();
    }
    worker.onerror=worker.onmessageerror=fail;
    worker.onmessage=({data})=>{
      if (closed) return;
      if (data==='ready') { clearTimeout(timer); ready=true; resolve(true); return; }
      if (!(data instanceof Int16Array)) return fail();
      pending--;
      if (!pending) clearTimeout(timer);
      stats.aec_frames=(stats.aec_frames||0)+data.length/160;
      enqueue(data);
    };
    return {tap,close,loaded,push(pcm){
      // Initial buffered speech predates the first speaker output.
      if (!ready) return enqueue(pcm);
      const reference=new Float32Array(pcm.length);
      tap.getFloatTimeDomainData(history);
      for(let i=0;i<pcm.length;i++) {
        const pos=Math.floor(history.length-(pcm.length-i)*step);
        reference[i]=history[pos] || 0;
      }
      if (pending++===0) timer=setTimeout(fail,600);
      worker.postMessage({pcm,reference},[pcm.buffer,reference.buffer]);
    }};
  }
  // Catch up after dialing without further raising the pitch. Overlap
  // similar waveforms only in the queued copy for RTP. The 22 ms fade
  // covers the entire 16–22 ms shift, including any transient in between.
  function overlapOpening(channel) {
    if (channel.length!==960) return 0;
    let skip=0, best=0.56;
    for (let shift=256;shift<=352;shift+=2) {
      let energy=0, error=0;
      for (let i=128;i<480;i++) {
        const a=channel[i], b=channel[i+shift];
        energy+=a*a+b*b;
        error+=(a-b)*(a-b);
      }
      if (energy>0.0004 && error<best*energy) { best=error/energy; skip=shift; }
    }
    if (skip) {
      for (let i=128;i<480;i++) channel[i]+=(channel[i+skip]-channel[i])*(i-128)/352;
      channel.copyWithin(480,480+skip);
    }
    return skip;
  }

  // Only the Android app transfers this private MessagePort to the paired top-level page.
  // The WebView never opens the mic, processes idle PCM or starts a second recorder.
  if (window.EvaDisplayNative?.hasWallMicrophone?.() && window.top===window && location.pathname==='/wand') {
    let port, mode='stop', call, armed, retry, timeout, failures=0, inputReady=false;
    function send(cmd) { port?.postMessage(cmd); }
    function change(next) {
      if (mode===next) return;
      clearTimeout(retry);
      inputReady=false; mode=next;
      send(mode);
    }
    function fail() {
      const current=call;
      change('stop');
      if (current) { current.fail(); return; }
      if (!armed) return;
      armed.status(false);
      retry=setTimeout(()=>{ if (armed && !call) change('arm'); },Math.min(15000,1000*2**Math.min(4,failures++)));
    }
    window.addEventListener('message',e=>{
      if (e.data!=='eva-wall-mic-v1' || e.source || e.ports?.length!==1) return;
      port?.close();
      port=e.ports[0];
      port.onmessage=({data})=>{
        if (typeof data!=='string') return;
        if (data.startsWith(':')) {
          send('ack');
          if (call) {
            try {
              const buf=atob(data.slice(1));
              if (!buf.length || buf.length%640 || buf.length>64000) throw Error();
              call.push(new Int16Array(Uint8Array.from(buf,x=>x.charCodeAt(0)).buffer));
            } catch (_) { fail(); }
          }
        } else if (data==='ready' && mode==='arm') {
          failures=0; inputReady=true; armed?.status(true);
        } else if (data==='wake') {
          if (mode==='arm' && armed && !call) armed.wake();
          if (!call) send(mode);
        } else if (data==='failed') fail();
      };
      send(mode);
    });
    window.evaNativeMic={
      wakeHeaders() { return inputReady && mode==='arm' ? {'X-Eva-Wall-Wake':'android-audiorecord'} : {}; },
      arm(wake,status) {
        if (call || mode==='arm' || retry && armed) return;
        armed={wake,status}; change('arm');
      },
      stop() {
        armed=null; clearTimeout(retry); retry=null;
        if (!call) change('stop');
      },
      finish() {
        clearTimeout(timeout);
        call?.close(); call=null;
        this.stop();
      },
      speaker(stream,signal) { return wallSpeaker(call?.ctx,stream,signal,call?.aec?.tap,call); },
      async open(onError, wakeClient) {
        const identification=new AbortController();
        let ctx, dest;
        const queue=[];
        let live=false, monitor, timer, samples=0, next=0, ended=false, prev=0, hp=0;
        let quietSamples=0, spoke=false, lastVoice, lag;
        function take() {
          let packet;
          // Drain only old, nearly silent packets from the native startup
          // queue. Preserve the lead-in and a full pause between utterances.
          do {
            packet=queue.shift();
            const {frame}=packet;
            samples-=frame.length;
            if (packet.opening) break;
            if (frame.some(x=>Math.abs(x)>14)) {
              spoke=true; quietSamples=0;
              break;
            }
            quietSamples+=frame.length;
          } while (samples>=(spoke ? 960 : 3840) && (!spoke || quietSamples>12800) &&
                   queue.slice(0,3).every(f=>f.frame.every(x=>Math.abs(x)<=14)));
          return packet;
        }
        // Only RTP waits for the audio clock. Identification and local
        // recognition already received each retained frame in capture order.
        function pump() {
          if (!live || ended || !queue.length || timer) return;
          const delay=next-ctx.currentTime;
          if (delay>0.10) {
            timer=setTimeout(()=>{timer=null;pump();},Math.ceil((delay-0.07)*1000));
            return;
          }
          const {frame,captured,voiced}=take();
          const buf=ctx.createBuffer(1,frame.length,16000);
          const chan=buf.getChannelData(0);
          for (let i=0;i<frame.length;i++) chan[i]=frame[i]/32768;
          const node=ctx.createBufferSource();
          node.buffer=buf;
          node.connect(dest);
          node.onended=()=>node.disconnect();
          const overlap=samples>6400 && !call.aec ? overlapOpening(chan) : 0;
          const rate=samples>6400 && !overlap ? 1.18 : samples>0 ? 1.06 : 1;
          const duration=buf.duration-overlap/16000;
          node.playbackRate.value=rate;
          // Add startup headroom once. A late callback inside that margin
          // can still schedule contiguously with the preceding packet.
          if (next<=ctx.currentTime) next=ctx.currentTime+0.012;
          node.start(next,0,duration);
          next+=duration/rate;
          if (voiced) lag=Math.max(0,Math.round(Date.now()-captured-frame.length/16+(next-ctx.currentTime)*1000));
          pump();
        }
        // The local recognizer consumes live, echo-cancelled frames on arrival.
        // The RTP queue may still be catching up with the start of the call.
        function observeInput(frame,captured) {
          let voiced=false;
          for (let i=0;i<frame.length;i+=320) {
            let square=0;
            for (let j=i;j<i+320;j++) {
              const sample=frame[j]/32768;
              hp=0.957*(hp+sample-prev); prev=sample; square+=hp*hp;
            }
            const rms=Math.sqrt(square/320);
            if (rms>0.004) { lastVoice=captured+(i+320)/16; voiced=true; }
            monitor?.feed(frame.subarray(i,i+320),rms,0.004);
          }
          return voiced;
        }
        function deadline() {
          clearTimeout(timeout);
          timeout=setTimeout(fail,4000);
        }
        call={
          get ctx(){return ctx;}, fail:onError, get lastVoice(){return lastVoice;}, get lag(){return lag;},
          push(pcm) {
            deadline();
            if (call.aec) call.aec.push(pcm);
            else call.enqueue(pcm);
          },
          enqueue(pcm) {
            if (ended) return;
            if (wakeClient) {
              const first=[];
              for (let i=0;i<pcm.length;i+=320) first.push(pcm.subarray(i,i+320));
              identifyAfterWake(wakeClient,first,identification.signal);
              wakeClient=null;
            }
            samples+=pcm.length;
            if (samples>16000*16) return fail();
            const start=Date.now()-pcm.length/16;
            for (let i=0;i<pcm.length;i+=960) {
              const frame=pcm.subarray(i,i+960), captured=start+i/16;
              queue.push({frame,captured,opening:!!monitor && !live,voiced:!!monitor && observeInput(frame,captured)});
            }
            pump();
          },
          close() {
            identification.abort(); call?.aec?.close(); ended=true; queue.length=0; clearTimeout(timer);
            dest?.stream.getTracks().forEach(track=>track.stop());
            ctx?.close().catch(()=>{});
          }
        };
        armed=null; change('talk'); deadline();
        // Dispatch the activated tap before opening the device clock or ICE.
        // Android already captures on a wake. Both use the same startup queue.
        if (!wakeClient) await new Promise(resolve=>setTimeout(resolve,0));
        if (ended) return null;
        try {
          ctx=new AudioContext({latencyHint:'interactive'});
          dest=ctx.createMediaStreamDestination();
          ctx.resume().catch(()=>{if (!ended) fail();});
        } catch (error) {
          this.finish();
          throw error;
        }
        return {stream:dest.stream,ctx, get closed(){return ended;},
          enableAec(stats){ call.aec=nativeAec(ctx,call.enqueue,onError,stats); return call.aec.loaded; },
          observe(mon) {
            if (ended || live || monitor) return;
            monitor=mon;
            const opening=[];
            while (queue.length) {
              const packet=take();
              packet.opening=true;
              packet.voiced=observeInput(packet.frame,packet.captured);
              opening.push(packet);
            }
            queue.push(...opening);
            samples=opening.reduce((n,p)=>n+p.frame.length,0);
          },
          start(mon) {
            if (ended || live) return;
            this.observe(mon);
            live=true;
            pump();
          }};
      }
    };
  }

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

  // A loaded detector can outlive its WebView input. The device may even
  // keep delivering silent callbacks after the microphone track has ended.
  let nextWakeRestart = 0;
  function watchWallInput(opts, inputReady, hasRun) {
    if (!opts.localDisplay || !opts.canRearm || !window.pauseEvaWallAudio ||
        !window.resumeEvaWallAudio) return opts.closeDetector;
    const {ctx, stream} = opts;
    let missingSince = 0;
    const timer = window.setInterval(() => {
      const track = stream.getAudioTracks()[0];
      if (!opts.canRearm() || window.document.hidden || track?.muted || track?.enabled === false ||
          inputReady() || (ctx.state === 'suspended' && !hasRun())) {
        missingSince = 0;
        return;
      }
      const now = Date.now();
      if (!missingSince) {
        missingSince = now;
        // Never await a browser gesture or reopen the mic on a brief interruption.
        if (ctx.state === 'suspended' || ctx.state === 'interrupted') ctx.resume().catch(() => {});
        return;
      }
      if (now - missingSince < 4000 || now < nextWakeRestart) return;
      nextWakeRestart = now + 60000;
      // The display owns the microphone. Reuse its synchronous lifecycle pair
      // while idle so it disposes the graph and worker before opening a new one.
      window.pauseEvaWallAudio();
      window.resumeEvaWallAudio();
    }, 2000);
    return () => { window.clearInterval(timer); opts.closeDetector?.(); };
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

    // 20 ms frames. Keep 400 ms before onset and at most 5 s per local check.
    const PCM_RATE = 16000;
    const FRAME_MS = 20;
    const display = opts.localDisplay || Boolean(window.EvaDisplayNative);
    const SILENCE_CUTOFF_MS = 300;
    const MAX_UTTERANCE_SAMPLES = 80000; // 5.0 s @ 16 kHz
    const MIN_UTTERANCE_SAMPLES = 4800;  // 0.30 s @ 16 kHz
    const PRE_ROLL_MAX_SAMPLES = 40000;  // 2.5 s circular ring buffer

    let inSpeech = false, localComplete = false;
    let speechChunks = [], leadFrames = 0, prefixChecked = false;
    let quiet, lastFrame = 0;
    let speechSamples = 0, speechActiveMs = 0, silenceMs = 0;
    let noiseFloor = 0.008, softStart = false, firstPeak = 0, trough = 0, varied = false;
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

    function resetCandidate() {
      inSpeech = softStart = varied = false;
      speechChunks = [];
      quiet = undefined;
      speechSamples = speechActiveMs = silenceMs = 0;
      clearRing();
    }

    // A soft "hé" may precede the louder syllable that opens the gate.
    // Keep an earlier onset only for a local retry, never for the sender.
    function quietLead() {
      const first = leadFrames - 4;
      if (first < 2) return;
      const floor = Math.max(0.0015, noiseFloor * 1.5) * 32768;
      let start = leadFrames, gap = 0, voiced = 0;
      for (let i = leadFrames - 1; i >= Math.max(0, leadFrames - 12); i--) {
        let sum = 0;
        for (const sample of speechChunks[i]) sum += sample * sample;
        if (sum > floor * floor * speechChunks[i].length) {
          gap = 0;
          voiced++;
          start = i;
        } else if (++gap > 3) break;
      }
      if (voiced >= 3 && start < first)
        return speechChunks.slice(Math.max(0, start - 2), first);
    }

    function handleFrame(pcm16, rms, frameMs) {
      // Use the same room estimate through handover. Never let a quiet
      // correction disappear behind the original fixed 0.016 RMS gate.
      const tailFloor = display ? Math.min(0.016, Math.max(0.003, noiseFloor * 2.2)) : 0.016;
      if (isPaused() || opts.onFrame?.(pcm16, rms, tailFloor)) {
        resetCandidate();
        return;
      }
      if (opts.localDisplay) lastFrame = Date.now();
      if (!inSpeech) noiseFloor = noiseFloor * 0.985 + Math.min(rms, 0.06) * 0.015;
      // In a quiet room the display can hear a soft opening. Require a second
      // rise after a dip before sending it to the local keyword detector.
      const normal = Math.max(0.015, noiseFloor * 2.8);
      const start = display ? Math.min(normal, Math.max(0.0045, noiseFloor * 3)) : normal;
      const threshold = display && inSpeech
        ? Math.max(softStart ? 0.003 : 0.009, noiseFloor * 1.65) : start;
      if (inSpeech && softStart && !varied) {
        firstPeak = Math.max(firstPeak, rms);
        if (rms < firstPeak * 0.65) trough = Math.min(trough, rms);
        varied = rms > normal || (rms > start && rms > trough * 1.4);
        if (!varied && speechActiveMs >= 480 && !silenceMs && rms > threshold) {
          noiseFloor = Math.max(noiseFloor, rms);
          resetCandidate();
          onSpeechState('idle');
          return;
        }
      }
      if (rms > threshold) {
        if (!inSpeech) {
          inSpeech = true;
          softStart = display && rms <= normal;
          firstPeak = rms;
          trough = Infinity;
          varied = !softStart;
          const pre = takeRecentPreRoll(6400); // 400 ms lead-in so first syllable never clips
          clearRing(); // A lead-in belongs to exactly one contiguous utterance.
          prefixChecked = localComplete = false;
          leadFrames = pre.chunks.length;
          speechChunks = pre.chunks;
          if (opts.localDisplay) quiet = quietLead();
          speechSamples = pre.total;
          onSpeechState('speech');
        }
        silenceMs = 0;
        speechActiveMs += frameMs;
      } else if (inSpeech) {
        silenceMs += frameMs;
      } else {
        return pushRing(pcm16);
      }
      speechChunks.push(pcm16);
      speechSamples += pcm16.length;

      // Verify a prefix while the speaker continues. Keep the whole utterance
      // for a normal second pass if the prefix was ambiguous or too short.
      if (opts.localDisplay) {
        // Preserve 80 ms before the rise. The detector sees at most 1.285 s.
        // Try early, then once with the complete window, even in a long sentence.
        const count = speechChunks.length - leadFrames;
        if (varied && speechActiveMs >= 160 && !localComplete &&
            ((!prefixChecked && count >= 46) || count >= 65)) {
          prefixChecked = true;
          localComplete = count >= 65;
          const speech = speechChunks.slice(Math.max(0, leadFrames - 4));
          if (localComplete) opts.onUtterance('', PCM_RATE, speech, quiet);
          else opts.onPrefix('', PCM_RATE, speech, quiet);
        }
      } else if (display && opts.onPrefix && !prefixChecked && varied && !silenceMs &&
          speechChunks.length - leadFrames >= 52 && speechActiveMs >= 380) {
        prefixChecked = true;
        opts.onPrefix(pcm16ChunksToBase64(speechChunks, speechSamples), PCM_RATE,
                      speechChunks.slice(leadFrames));
      }

      // A brief hesitation between the name and the question should not
      // send two independently decoded clips. Keep the normal cutoff for long phrases.
      // A knock or a chair moving before the greeting must not own the
      // next wake window. An accepted tail keeps collecting across this gap.
      const endSilence = opts.localDisplay ? (speechActiveMs < 160 ? 160 : 240)
        : display && speechSamples - leadFrames * 320 - silenceMs * 16 <= 20800 ? 480 : SILENCE_CUTOFF_MS;
      if (silenceMs >= endSilence || speechSamples >= MAX_UTTERANCE_SAMPLES) {
        const captured = speechChunks, quietLeadIn = quiet, lastSpeech = captured.length - silenceMs / FRAME_MS;
        const total = speechSamples;
        const check = varied && total >= MIN_UTTERANCE_SAMPLES && speechActiveMs >= 160;
        resetCandidate();
        if (opts.localDisplay) {
          if (check && !localComplete) {
            onSpeechState('checking');
            onUtterance('', PCM_RATE, captured.slice(Math.max(0, leadFrames - 4)), quietLeadIn);
          } else onSpeechState('idle');
        } else if (check) {
          onSpeechState('checking');
          onUtterance(pcm16ChunksToBase64(captured, total), PCM_RATE, captured.slice(leadFrames, lastSpeech));
        } else {
          onSpeechState('idle');
        }
      }
    }

    let procNode = null;
    if (!opts.legacyProcessor && ctx.audioWorklet && typeof AudioWorkletNode !== 'undefined') {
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
          resetCandidate();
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
    retryCount = 0;
    opts.startDetector?.();
    let reportStart = true;
    function inputReady() {
      const track = stream.getAudioTracks?.()[0];
      return ctx.state === 'running' && stream.active !== false && track?.readyState !== 'ended' &&
        !track?.muted && track?.enabled !== false && lastFrame && Date.now() - lastFrame <= 2500;
    }
    return {
      src, filter, proc: procNode, zeroGain,
      closeDetector: watchWallInput(opts, inputReady, () => Boolean(lastFrame)),
      // Piggyback on the paired dashboard refresh. No audio, levels or
      // device identifier. A loaded worker alone does not prove a running mic.
      wakeHeaders() {
        if (!opts.detectorReady?.() || !inputReady()) return {};
        const mode = ctx.sinkId?.type === 'none' ? 'capture-silent' : 'capture-default';
        const headers = {'X-Eva-Wall-Wake': procNode.port ? mode + '-worklet' : mode};
        if (reportStart && window.EvaDisplayNative) {
          reportStart = false;
          headers['X-Eva-Wall-Input'] = 'separate';
        }
        return headers;
      }
    };
  };

  // A fresh Android renderer can race the previous microphone release.
  // Never turn a temporary acquisition failure into a permanent user opt-out.
  let retryCount = 0;
  window.evaRetryWallInput = function (error, current, start) {
    if (!window.EvaDisplayNative || !['NotReadableError','AbortError','InvalidStateError','NotFoundError'].includes(error?.name)) return false;
    const delay = Math.min(30000, 1200 * 2 ** Math.min(retryCount++, 5));
    const retry = () => {
      if (!current()) return;
      if (window.document.hidden) { setTimeout(retry, 4000); return; }
      start();
    };
    setTimeout(retry, delay);
    return true;
  };

  window.evaOpenWallMicrophone = async function () {
    try {
      return await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        video: false
      });
    } catch (error) {
      if (error?.name === 'NotAllowedError' || error?.name === 'SecurityError') throw error;
      return navigator.mediaDevices.getUserMedia({ audio: true, video: false });
    }
  };

  let tap = null, tapTimeout;
  window.takeEvaTap = function () {
    const current = tap;
    tap = null;
    if (tapTimeout) clearTimeout(tapTimeout);
    return current;
  };
  window.bindEvaTap = function (button, eligible) {
    const cancel = () => window.takeEvaTap()?.abort();
    button.addEventListener('pointerdown', event => {
      if (!event.isPrimary || event.button !== 0 || !eligible()) return;
      cancel();
      tap = window.createEvaWakeTail();
      tapTimeout = setTimeout(cancel, 1800);
    });
    button.addEventListener('pointercancel', cancel);
    window.addEventListener('pagehide', cancel);
  };

  // One worker per microphone graph. A failed worker must never silently upload
  // room audio. A tap remains available and retries load only the static assets.
  function createWallDetector(opts) {
    let worker, request, timeout, retry, serial = 0, ready = false, closed = false;
    function finish(detected) {
      const current = request;
      request = null;
      if (current) { clearTimeout(current.deadline); current.resolve(detected); }
    }
    function stop() {
      clearTimeout(timeout);
      clearTimeout(retry);
      worker?.terminate();
      worker = null;
      ready = false;
      finish(false);
    }
    function offline() {
      stop();
      if (closed || !opts.current()) return;
      opts.localStatus?.('offline');
      retry = setTimeout(start, 15000);
    }
    function send() {
      if (!ready || !request) return;
      const {id, pcm, offset} = request;
      try { worker.postMessage({id, pcm, offset}, [pcm.buffer]); }
      catch (_) { offline(); }
    }
    function start() {
      if (closed || !opts.current()) return;
      try {
        const owner = worker = new Worker('/internal/v1/appliance/static/eva-wake-local.js');
        timeout = setTimeout(offline, 5000);
        worker.onerror = worker.onmessageerror = () => { if (worker === owner) offline(); };
        worker.onmessage = ({data}) => {
          if (worker !== owner) return;
          if (!ready) {
            if (data?.ready !== true) return offline();
            clearTimeout(timeout);
            ready = true;
            opts.localStatus?.('ready');
            send();
          } else if (request && data?.id === request.id) finish(data.detected === true);
        };
      } catch (_) { offline(); }
    }
    return {
      start,
      close() { closed = true; stop(); },
      ready: () => ready && !closed,
      check(frames, quiet) {
        if (!worker || request) return Promise.resolve(false);
        // Transfer a private copy. The original, including every sample following
        // the name, belongs to the opening buffer until the connection is ready.
        const offset = (quiet?.length || 0) * 320;
        const pcm = new Int16Array(offset + Math.min(20560, frames.length * 320));
        if (offset) frames = quiet.concat(frames);
        for (let i = 0; i * 320 < pcm.length; i++) {
          pcm.set(frames[i].subarray(0, pcm.length - i * 320), i * 320);
        }
        return new Promise(resolve => {
          request = {id: ++serial, pcm, offset, resolve, deadline:setTimeout(offline, ready ? 1500 : 5000)};
          send();
        });
      }
    };
  }

  function identifyAfterWake(clientId, speech, signal) {
    if (signal?.aborted) return;
    const frames = speech.slice(0, 100);
    const controller = new AbortController();
    const cancel = () => controller.abort();
    signal?.addEventListener('abort', cancel, {once:true});
    const timeout = setTimeout(cancel, 3500);
    fetch('/internal/v1/appliance/living/local-wake', {
      method:'POST', credentials:'same-origin', signal:controller.signal,
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({client_id:clientId, audio_pcm_b64:pcm16ChunksToBase64(frames, frames.length * 320)})
    }).catch(() => {}).finally(() => {
      clearTimeout(timeout);
      signal?.removeEventListener('abort', cancel);
    });
  }

  // Check one clip at a time. Audio following each candidate stays private
  // until its own verified wake transfers the buffer to the live session.
  window.createEvaWakeVerifier = function (opts) {
    const local = opts.localDisplay ? createWallDetector(opts) : null;
    let checking = null, pending = null, following = null, prefixEnabled = true;
    const blocked = () => !opts.current() || opts.blocked() || Boolean(opts.session());
    const valid = clip => !tap && !blocked() && !clip.cancelled && clip.generation === opts.generation();
    async function runCheck(clip) {
      checking = clip;
      const controller = new AbortController();
      const deadline = setTimeout(() => controller.abort(), 6500);
      try {
        if (local) {
          if (await local.check(clip.speech, clip.quiet) && !controller.signal.aborted && valid(clip)) {
            clip.tail.localWake = true;
            clip.tail.prefix = true;
            clip.tail.prepend(clip.speech);
            opts.trigger('', clip.tail);
            const accepted = opts.session();
            if (accepted?.postWakeCap === clip.tail)
              identifyAfterWake(opts.clientId, clip.speech, accepted.connectAbort?.signal);
          }
          return;
        }
        const res = await fetch('/internal/v1/appliance/living/wake-check', {
          method: 'POST', credentials: 'same-origin', signal: controller.signal,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ audio_pcm_b64: clip.b64, prefix: Boolean(clip.prefix), client_id: opts.clientId, src_sample_rate: clip.sr })
        });
        const d = res.ok && await res.json();
        // Older CPU-only installations should pay for at most one speculative check.
        if (clip.prefix && d?.engine?.startsWith('nl-local-')) prefixEnabled = false;
        const complete = !clip.prefix || d?.engine === 'nl-gpu-confirmed' ||
          d?.engine === 'nl-gpu-corroborated' || d?.engine === 'rust-prefix';
        if (complete && d?.detected && !controller.signal.aborted && valid(clip)) {
          // A separate wake without a question must never elicit an invented reply.
          if (clip.prefix || d.buffer_opening) {
            // A partial decode may be wrong. Use it solely to open the peer.
            clip.tail.prefix = true;
            clip.tail.prepend(clip.speech);
            opts.trigger('', clip.tail);
          } else {
            if (d.remainder_nl && Array.isArray(clip.speech)) clip.tail.prepend(clip.speech);
            opts.trigger(d.remainder_nl || '', clip.tail);
          }
        }
      } catch (_err) {
        // A timeout or rejected check cannot open the microphone to the provider.
      } finally {
        clearTimeout(deadline);
        if (opts.session()?.postWakeCap !== clip.tail) clip.tail.abort();
        const next = pending;
        checking = null;
        pending = following;
        following = null;
        if (next && valid(next)) runCheck(next);
        else {
          next?.tail.abort();
          pending?.tail.abort();
          pending = null;
          if (opts.current()) opts.idle();
        }
      }
    }
    return {
      localDisplay: Boolean(local),
      startDetector: local?.start,
      detectorReady: local?.ready,
      canRearm: () => !tap && !checking && !pending && !following && !blocked(),
      closeDetector: () => local?.close(),
      isPaused() {
        if (opts.current() && (opts.session()?.postWakeCap || opts.session()?.speakerMon?.feed)) return false;
        if (!blocked()) return false;
        if (checking) { checking.cancelled = true; checking.tail.abort(); }
        pending?.tail.abort();
        following?.tail.abort();
        pending = following = null;
        return true;
      },
      onFrame(frame, rms, tailFloor) {
        const session = opts.session();
        if (session) {
          session.postWakeCap?.push(frame, rms, tailFloor);
          session.speakerMon?.feed?.(frame, rms, tailFloor);
          return true;
        }
        if (tap) { tap.push(frame, rms, tailFloor); return true; }
        checking?.tail.push(frame, rms, tailFloor);
        pending?.tail.push(frame, rms, tailFloor);
        following?.tail.push(frame, rms, tailFloor);
        return false;
      },
      onPrefix(b64, sr, speech, quiet) {
        if (!prefixEnabled || checking || pending || blocked() || tap) return;
        runCheck({ b64, sr, speech, quiet, prefix:true, generation:opts.generation(), tail:window.createEvaWakeTail() });
      },
      onUtterance(b64, sr, speech, quiet) {
        const clip = { b64, sr, speech, quiet, generation: opts.generation(), tail: window.createEvaWakeTail() };
        // A slow speculative check must still be followed by its full clip.
        // Keep only one more candidate in case the next phrase is a new wake.
        if (!checking) runCheck(clip);
        else if (checking.prefix && pending) { following?.tail.abort(); following = clip; }
        else { pending?.tail.abort(); pending = clip; }
      }
    };
  };

  // Frames start immediately after the submitted wake clip, before the verifier replies.
  // Keep them local until the wake is confirmed and the provider is ready.
  window.createEvaWakeTail = function () {
    const chunks = [];
    let opening = [];
    let voiced = 0, quiet = 0, low = 0, stopped = false, finishing = false;
    let minimum = Infinity, peak = 0, lastFloor = 0.016;
    let resolveEnd, timer, direct, pending, overflow = false, forwarding = false;
    // The local endpoint accepts 900 kB, including base64. Cap display
    // openings at 20 seconds inclusive of the prefix (854 kB on the wire).
    const limit = () => direct ? 1000 : 600;
    function waitForPause() {
      return new Promise(resolve => {
        resolveEnd = resolve;
        // A live display has its own setup watchdog. A long utterance must
        // reach a pause before we can release the mic without sending a suffix.
        if (!direct || forwarding) timer = setTimeout(abort, (limit() - chunks.length) * 20);
      });
    }
    function decode(clientId, signal) {
      if (pending?.version === voiced) return pending.result;
      const clip = opening.concat(chunks.slice(0, chunks.length - Math.max(0, quiet - 15)));
      const result = fetch('/internal/v1/appliance/living/stt', {
        method: 'POST', credentials: 'same-origin', signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ audio_pcm_b64: pcm16ChunksToBase64(clip, clip.length * 320), client_id: clientId || '' })
      }).then(r => r.ok ? r.json() : null).catch(() => null);
      pending = {version:voiced, result};
      return result;
    }
    function settle() {
      if (timer) clearTimeout(timer);
      if (resolveEnd) resolveEnd();
      resolveEnd = null;
    }
    function abort() {
      stopped = true;
      direct = pending = null;
      opening = [];
      chunks.length = 0;
      settle();
    }
    return {
      prepend(frames) {
        if (!stopped && !finishing) opening = frames;
      },
      prepare(clientId, signal, prefix, {tap = false, monitor} = {}) {
        if (stopped || direct || signal.aborted) return;
        // Hold the original audio through negotiation. Only a text backend calls finish().
        direct = {clientId, signal, prefix, original:opening, stream:tap || this.localWake === true};
        if (tap && monitor?.feed) {
          // A shared mic may already hold speech from pointerdown. Only these
          // frames predate the normal per-session speaker monitor.
          for (const pcm of chunks) {
            let square = 0;
            for (const sample of pcm) square += sample * sample;
            monitor.feed(pcm, Math.sqrt(square / pcm.length) / 32768, lastFloor);
          }
        }
        if (!prefix) opening = []; // Full wake-check already returned the spoken request.
        if (prefix && opening.length) voiced += opening.length;
        if (!direct.stream && !overflow && voiced >= 5 && quiet >= 15) decode(clientId, signal);
      },
      push(frame, rms, tailFloor = 0.016) {
        if (stopped) return;
        if (overflow || chunks.length + (direct ? opening.length : 0) >= limit()) {
          if (!direct || forwarding) return abort();
          // Silence while waiting for a decode need not grow the buffer.
          if (!overflow && quiet >= 15 && rms <= tailFloor) return;
          overflow = true;
          chunks.length = 0;
          opening = [];
          pending = null;
          quiet = rms > tailFloor ? 0 : quiet + 1;
          if (quiet >= 15) settle();
          return;
        }
        chunks.push(frame);
        lastFloor = tailFloor;
        // The room gate decides when to listen. Once the name was heard,
        // quieter speech is still part of the question, even before prepare().
        low = rms <= Math.min(0.0025, tailFloor) ? low + 1 : 0;
        minimum = Math.min(minimum, rms);
        peak = Math.max(peak, rms);
        if (rms > tailFloor) { voiced++; quiet = 0; }
        else quiet++;
        if (resolveEnd && quiet >= 15) settle();
        else if (direct && !direct.stream && !finishing && quiet === 15 && voiced >= 5)
          decode(direct.clientId, direct.signal);
      },
      abort,
      async forward(sender, mic, ctx, signal) {
        if (finishing || stopped || signal.aborted) throw new Error('cancelled');
        finishing = true;
        forwarding = true;
        const stream = Boolean(direct?.stream);
        let dest, isolated;
        const release = () => {
          const owned = isolated;
          isolated = null;
          owned?.close();
        };
        try {
          if (overflow) throw new Error('incomplete');
          if (!opening.length && !voiced && !(stream && chunks.length > low)) return false;
          if (!ctx || !sender?.replaceTrack || mic.enabled) throw new Error('no muted sender');
          if (ctx.state === 'suspended') await ctx.resume();
          if (stopped || signal.aborted) throw new Error('cancelled');
          isolated = displayOpening();
          if (isolated) signal.addEventListener('abort', release, {once:true});
          if (!isolated) dest = ctx.createMediaStreamDestination();
          await sender.replaceTrack(isolated?.track || dest.stream.getAudioTracks()[0]);
          // One RTP path. Never play to the local speaker or also send a text command.
          // Keep capturing corrections while the buffered question catches up.
          let sent = 0, steadyLevel = 0;
          while (!stopped && !signal.aborted) {
            // Once the peer is ready, start the actual question even if the
            // speaker is still talking. Keep recording while the buffer drains.
            if (!stream && voiced && quiet < 15) await waitForPause();
            if (stopped || signal.aborted) break;
            // A sub-100ms spike after the complete opening has crossed RTP
            // cannot be a new command. Hand the original track back once.
            if (!stream && voiced && voiced < 5 && (!sent || !direct)) break;
            // Keep a short release after the last voiced frame. Dropping every
            // below-threshold frame can cut the final consonant off the question.
            // Keep a soft question across any number of replays. Yield on two
            // consecutive, nearly constant windows at the same level (e.g. fan).
            // Even fluctuating noise must return control to the live microphone.
            const steady = stream && sent && chunks.length >= 25 && peak <= minimum * 1.5;
            const room = steady && steadyLevel && Math.max(peak, steadyLevel) <= Math.min(peak, steadyLevel) * 1.5;
            steadyLevel = steady ? peak : 0;
            const softCatchup = stream && chunks.length - low >= 2;
            const done = stream && (room || sent >= limit());
            const trim = stream ? Math.max(0, low - 8) : quiet;
            const frames = done || (sent && !voiced && !softCatchup) || (voiced && voiced < 5 && !stream)
              ? [] : opening.concat(chunks.slice(0, chunks.length - trim));
            if (!frames.length) {
              await sender.replaceTrack(mic);
              return sent > 0;
            }
            opening = [];
            chunks.length = voiced = quiet = low = peak = 0;
            minimum = Infinity;
            const first = !sent;
            sent += frames.length;
            if (!stream && sent > limit()) break;
            if (signal.aborted) throw new Error('cancelled');
            if (isolated) await isolated.play(frames, signal, first && stream);
            else await playOpening(ctx, dest, frames, signal, first && stream);
          }
          throw new Error('incomplete');
        } finally {
          signal.removeEventListener('abort', release);
          release();
          if (dest) dest.stream.getTracks().forEach(track => track.stop());
          abort();
        }
      },
      async finish(clientId, signal, backup) {
        if (finishing || stopped || signal.aborted) throw new Error('cancelled');
        finishing = true;
        try {
          while (!stopped && !signal.aborted) {
            if ((voiced || overflow) && quiet < 15) await waitForPause();
            if (stopped || signal.aborted) break;
            if (overflow) return {discarded:true};
            if (!voiced) return '';
            // A short correction must not silently turn into permission for the prefix.
            if (voiced < 5) {
              if (direct) return {discarded:true};
              break;
            }
            const submitted = voiced;
            const result = await decode(clientId, signal);
            if (stopped || signal.aborted) break;
            // Keep the uplink muted during recognition. A correction invalidates
            // the older transcript and is decoded together with the original.
            if (overflow || voiced !== submitted) continue;
            const text = String(result?.transcript || result?.text || '').trim();
            if (!result || result.ok === false) break;
            if (!text) {
              // No command has crossed the peer yet. Only this confirmed display
              // opening may use the existing sender, never a partial transcript.
              if (!direct || !backup || stopped || signal.aborted) break;
              opening = direct.original;
              finishing = false;
              await this.forward(backup.sender, backup.mic, backup.ctx, signal);
              return null;
            }
            if (direct?.prefix) {
              // Preserve the entire question, never speak an incomplete wake transcript.
              return text.replace(/^(?:h[eéè]+y?|hei|hoi|hallo|hai|hij|hi|ey)[\s,.:;!?-]*(?:eva|ewa|éva|e[ -]va)\b[\s,!.:?-]*/i, '').trim();
            }
            return text;
          }
          throw new Error('incomplete');
        } finally { abort(); }
      }
    };
  };

  // A short-lived sender must never become part of the continuous wake
  // graph. In particular, do not attach and then stop a MediaStreamDestination
  // on the UniFi AudioWorklet thread while that thread is still rendering.
  function displayOpening() {
    if (!window.EvaDisplayNative) return null;
    const Clock = window.AudioContext || window.webkitAudioContext;
    if (!Clock) return null;
    let clock;
    try { clock = new Clock({sinkId:{type:'none'},latencyHint:0.01}); }
    catch (_) { clock = new Clock(); }
    try {
      const dest = clock.createMediaStreamDestination();
      return {
        track:dest.stream.getAudioTracks()[0],
        async play(frames, signal, prime) {
          if (clock.state === 'suspended') await clock.resume();
          await playOpening(clock, dest, frames, signal, prime);
        },
        close() { clock.close().catch(()=>{}).finally(() => this.track.stop()); }
      };
    } catch (e) { clock.close().catch(()=>{}); throw e; }
  }

  function playOpening(ctx, dest, frames, signal, prime) {
    const buffer = ctx.createBuffer(1, frames.length * 320, 16000);
    const samples = buffer.getChannelData(0);
    let offset = 0;
    for (const frame of frames) {
      for (const value of frame) samples[offset++] = value / 32768;
    }
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(dest);
    return new Promise((resolve, reject) => {
      const cleanup = () => {
        source.onended = null;
        source.disconnect();
        signal.removeEventListener('abort', cancel);
      };
      function cancel() {
        cleanup();
        try { source.stop(); } catch (_ignored) {}
        reject(new Error('cancelled'));
      }
      source.onended = () => { cleanup(); resolve(); };
      signal.addEventListener('abort', cancel, {once:true});
      if (signal.aborted) return cancel();
      // Give a newly replaced track a few silent packets before the first
      // syllable. The ongoing microphone and later chunks have no such delay.
      try { source.start(prime && Number.isFinite(ctx.currentTime) ? ctx.currentTime + 0.12 : 0); }
      catch (error) { cleanup(); reject(error); }
    });
  }

  // A loud sound is not a conversation turn. Only submit the wall's local sample
  // on speech evidence from Realtime. Never forward transcript content to the verifier.
  window.evaNoteSpokenTurn = function (sess) {
    const id = sess?.sessionId;
    const input = sess?.dc?.evaDirect && sess.voiceInputId;
    if (sess) Object.assign(sess, {voiceSampleSent:false, voiceHasWords:false, voiceFragment:''});
    sess?.speakerMon?.finishTurn?.();
    fetch('/internal/v1/appliance/living/memory-sync', {
      method: 'POST', headers: { 'Content-Type': 'application/json', ...(id ? {'X-Eva-End-Speaker-Turn':id} : {}),
        ...(input ? {'X-Eva-End-Speaker-Input':input} : {}) }, body: '{}'
    }).catch(() => {});
  };

  window.evaWallSpeakerEvent = function (sess, ev) {
    const mon = sess.speakerMon;
    if (!mon) return;
    if (sess.pc && !sess.pc.evaTaskSpeaker) {
      sess.pc.evaTaskSpeaker = input => {
        if (!sess.sessionId || !input || !mon.flush || sess.voiceSampleSent) return null;
        const check=mon.flush(true,sess.sessionId+':'+input);
        if (!check || mon.sampleStatus?.()!=='submitted') return null;
        sess.voiceInputId=input;
        sess.voiceSampleSent=true;
        return {id:input,check,reason:'submitted'};
      };
      sess.pc.evaTaskCapture = enabled => mon.taskCapture?.(enabled);
    }
    const t = ev.type, role = ev.turn?.role;
    const start = (t === 'turn.created' && role === 'user') || t === 'input_audio_buffer.speech_started';
    const words = t === 'input_transcript.added' || t === 'conversation.item.input_audio_transcription.completed';
    const end = t === 'turn.done' && role === 'user';
    const request = t === 'delegation.created' || t === 'response.function_call_arguments.done';
    const id = ev.item_id || ev.turn?.id || ev.turn_id;
    if (start) {
      sess.voiceInputId = id;
      sess.voicePendingCheck = null;
      sess.voiceHeldCapture = undefined;
      // RTP can start playing before the final transcript. Seal only the
      // matching microphone window. Verification still requires actual words.
      if (sess.pc) sess.pc.evaHoldSpeaker = (input, recognition) => {
        if (!input || input !== sess.voiceInputId || sess.voiceSampleSent) return;
        mon.holdTurn?.();
        // Begin verification in parallel with the final transcript. No words,
        // no sample. submit() still awaits this same ID-bound check.
        sess.voiceHeldCapture ??= mon.captureId?.();
        const check=()=>{
          if (input === sess.voiceInputId && sess.voiceHasWords && !sess.voiceSampleSent) flushSpeaker();
        };
        // A final local clip can still be decoding when the remote peer
        // delegates. Keep the sealed sample until one route claims it.
        const begin=()=>recognition ? recognition.then(check) : check();
        if (sess.voiceHasWords) begin();
        else sess.voicePendingCheck=begin;
      };
      // A displaced start has no isolated sample. The live window may
      // already contain the next speaker. Never submit it for this ID.
      sess.voiceSampleSent = ev.withoutSample === true;
      if (sess.voiceSampleSent) {
        mon.discardTurn?.();
        if (sess.pc) sess.pc.evaProbe={id,reason:'displaced'};
      }
      sess.voiceHasWords = false;
      sess.voiceFragment = '';
      mon.beginTurn?.();
      if (!ev.turn?.transcript) return;
    }
    if ((words || end || t === 'input_audio_buffer.speech_stopped') &&
        id && sess.voiceInputId && id !== sess.voiceInputId) return;
    if (t === 'input_audio_buffer.speech_stopped' || t === 'response.created' ||
        (t === 'turn.created' && role === 'assistant')) mon.holdTurn?.();
    if (words || end || start) {
      const text = String(ev.turn?.transcript || ev.transcript || ev.delta || ev.text || ev.item?.text || '');
      // A stage direction can span deltas. Only count words outside annotations.
      if (text.trim()) {
        const input = t === 'input_transcript.added' ? (sess.voiceFragment || '') + text : text;
        sess.voiceFragment = input.slice(-512);
        sess.voiceHasWords = /[\p{L}\p{N}]/u.test(input.replace(/\[[^\]]*(?:\]|$)|\([^)]*(?:\)|$)|<[^>]*(?:>|$)/g, ''));
      }
    }
    if (sess.voiceHasWords && !sess.voiceSampleSent && sess.voiceInputId && (words || start))
      mon.noteWords?.();
    if (words && sess.voiceHasWords && sess.voicePendingCheck) {
      const begin=sess.voicePendingCheck;
      sess.voicePendingCheck=null;
      begin();
    }
    // A tool call, VAD marker or assistant response by itself is not speech.
    const ready = end || request || (role === 'assistant' && t === 'turn.created') ||
      t === 'conversation.item.input_audio_transcription.completed';
    function flushSpeaker() {
      sess.voiceSampleSent = true;
      // The final text may outlive its sealed microphone window. A newer
      // capture cannot verify these words, even on the fallback path.
      if (sess.voiceHeldCapture!==undefined && sess.voiceHeldCapture!==mon.captureId?.()) {
        if (sess.pc) sess.pc.evaProbe={id:sess.voiceInputId,reason:'displaced'};
        return;
      }
      const check=mon.flush?.();
      if (sess.pc && sess.voiceInputId) sess.pc.evaProbe={id:sess.voiceInputId,check,reason:mon.sampleStatus?.()};
    }
    if (!sess.voiceSampleSent && ready && sess.voiceHasWords) flushSpeaker();
    else if ((end || t === 'conversation.item.input_audio_transcription.completed') && !sess.voiceHasWords) {
      mon.discardTurn?.();
    }
  };

  // Collect locally on the shared wall mic, paused while Eva speaks.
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
      const shared = cfg.sharedFrames === true;
      const src = shared ? null : ctx.createMediaStreamSource(captureStream);
      // The cold browser tap has no wake pre-roll. Feed its opening buffer
      // every ~21 ms at 48 kHz, without changing native or shared capture.
      const coldTap = cfg.cloneTrack && typeof cfg.onPcm16Chunk === 'function';
      const sp = shared ? null : ctx.createScriptProcessor(coldTap ? 1024 : 2048, 1, 1);
      const zeroGain = shared ? null : ctx.createGain();
      if (zeroGain) zeroGain.gain.value = 0;
      const PCM_RATE = 16000;
      const sourceRate = ctx.sampleRate || PCM_RATE;
      const minIntervalMs = typeof cfg.minIntervalMs === 'number' ? cfg.minIntervalMs : 2500;
      let chunks = [];
      let totalSamples = 0;
      let activeFrames = 0;
      let silenceFrames = 0;
      let noiseFloor = 0.006;
      let ambientSuppressFloor = 0;
      // Only the wall shares the wake detector's room estimate. Keep this
      // separate from the provider's stream and server-side identity check.
      const wall = shared || cfg.wallMonitor === true;
      // Keep the latest continuous phrase intact until a speech boundary.
      // Cutting every 1.8s left a word or just silence for the final identity check.
      // AudioRecord sends unprocessed PCM. Realtime can hear quiet words
      // well below the browser gate. Preserve their onset for Silero on the
      // same turn, never assistant playback or audio from an earlier reply.
      const nativeMic = shared && !!window.EvaDisplayNative;
      const lead = [];
      let sampleStatus = 'empty';
      const windowSamples = wall ? 64000 : 40000;
      const levels = [];
      let lowActive = Infinity;
      let held = false, openingHeld = false, sampleExpiry = null, spokenTurn;
      let captureId=0;
      const resetWindow = () => {
        captureId++;
        lead.length = 0;
        chunks = []; totalSamples = 0; activeFrames = 0; silenceFrames = 0; burstPeakRms = 0;
        clearTimeout(sampleExpiry);
        sampleExpiry = null;
        held = openingHeld = false;
        spokenTurn = undefined;
        levels.length = 0;
        lowActive = Infinity;
      };
      // Negotiation and buffered playback can delay the very first turn event.
      // Keep at most one local window, never include the assistant's playback.
      function expireSample() {
        if (!sampleExpiry && totalSamples) sampleExpiry = setTimeout(resetWindow, 10000);
      }
      let ambientSuppressUntilMs = 0;
      let burstPeakRms = 0;
      let hpPrev = 0;
      let hpOut = 0;
      let stopped = false;
      let inFlight = false;
      let pendingPromise = null;
      let activeAbort = null;
      let lastSentAt = 0;
      let labelExpiry = null;
      let windowLeft = sourceRate;
      let weighted = 0;
      let frame = new Int16Array(320);
      let count = 0;
      let sumSq = 0;
      let hpSumSq = 0;

      let taskCapture=false;
      const flush = (force, binding) => {
        const paused = typeof cfg.isPaused === 'function' && cfg.isPaused();
        const allowCheck = typeof cfg.shouldCheck !== 'function' || cfg.shouldCheck();
        if (stopped || !allowCheck) return null;
        if (inFlight && (!wall || !activeFrames)) return pendingPromise;
        // A short final utterance can contain enough speech to score. Require
        // actual words, a current turn binding and the full server minimum.
        const boundTurn = wall && force && (binding || cfg.speakerTurn?.());
        const minSamples = force ? (boundTurn ? 4000 : 6800) : 14400;
        const minActiveFrames = force ? 5 : 16;
        if (totalSamples < minSamples || activeFrames < minActiveFrames) {
          sampleStatus = !totalSamples ? 'empty' : totalSamples < minSamples ? 'short' : 'quiet';
          if (wall && force && activeFrames >= minActiveFrames) {
            activeAbort?.abort();
            pendingPromise = null;
            inFlight = false;
            clearTimeout(labelExpiry);
            cfg.onUnverified?.();
          }
          if (force && !paused && Date.now() - lastSentAt > 2200 && typeof cfg.onNoSample === 'function') {
            cfg.onNoSample();
          }
          if (!force && silenceFrames >= 16) resetWindow();
          return pendingPromise;
        }
        if (!wall && !force && Date.now() - lastSentAt < minIntervalMs) return pendingPromise;
        // Don't submit a steady fan as speech when the room is quiet.
        if (wall && burstPeakRms < 0.018 && burstPeakRms < lowActive * 1.35) {
          sampleStatus = 'steady';
          if (silenceFrames >= 12 || totalSamples >= 28800) resetWindow();
          return null;
        }
        if (wall) activeAbort?.abort();
        sampleStatus = 'submitted';
        // Extra trailing quiet frames only bridge a possible pause. The server
        // still receives at most four seconds from the current native turn.
        const clip = totalSamples > windowSamples ? chunks.slice(0, windowSamples / 320) : chunks;
        const b64 = pcm16ChunksToBase64(clip, Math.min(totalSamples, windowSamples));
        const sentPeakRms = burstPeakRms;
        const prevLastSentAt = lastSentAt;
        resetWindow();
        inFlight = true;
        lastSentAt = Date.now();
        const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
        activeAbort = ctrl;
        const timer = wall && ctrl ? setTimeout(() => ctrl.abort(), 4000) : null;
        if (wall) {
          clearTimeout(labelExpiry);
          cfg.onChecking?.();
        }
        const reqPromise = fetch('/internal/v1/appliance/living/voice-check', {
          method: 'POST',
          credentials: 'same-origin',
          signal: ctrl ? ctrl.signal : undefined,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ audio_pcm_b64: b64, client_id: cfg.clientId || '', ...(wall ? {monitor_only:true, speaker_turn:boundTurn || cfg.speakerTurn?.()} : {}) })
        }).then(async (r) => {
          if (stopped || pendingPromise !== reqPromise) return;
          if (!r.ok) {
            if (typeof cfg.onCheckError === 'function') cfg.onCheckError('check_failed', r.status);
            return;
          }
          const d = await r.json().catch(() => null);
          if (stopped || pendingPromise !== reqPromise) return;
          if (!d || !d.match) {
            if (typeof cfg.onCheckError === 'function') cfg.onCheckError('check_failed', 0);
            return;
          }
          if (d.match.status === 'no_speech') {
            // Ambient household sound (cough, footsteps, coffee machine): briefly suppress steady hum
            // at this level (capped at 0.055 and auto-expiring after 4.5s — never latches onto speech!)
            // and restore lastSentAt so Pocket utterance-end diagnostics remain accurate.
            if (wall) cfg.onUnverified?.();
            lastSentAt = prevLastSentAt;
            if (!wall && sentPeakRms > 0) {
              ambientSuppressFloor = Math.min(0.055, sentPeakRms * 1.15);
              ambientSuppressUntilMs = Date.now() + 4500;
            }
            return;
          }
          ambientSuppressFloor = 0;
          ambientSuppressUntilMs = 0;
          if (wall && cfg.onUnverified && d.match.status === 'household_voice_candidate') {
            labelExpiry = setTimeout(() => { if (!stopped) cfg.onUnverified(); }, 35000);
          }
          if (typeof cfg.onMatch === 'function') cfg.onMatch(d.match);
        }).catch(() => {
          if (!stopped && pendingPromise === reqPromise && typeof cfg.onCheckError === 'function') cfg.onCheckError('check_failed', 0);
        }).finally(() => {
          if (timer) clearTimeout(timer);
          if (activeAbort === ctrl) activeAbort = null;
          if (pendingPromise === reqPromise) {
            pendingPromise = null;
            inFlight = false;
          }
        });
        pendingPromise = reqPromise;
        return reqPromise;
      };

      function observe(frame, gateRms, paused, allowCheck, roomFloor) {
        if (held) return;
        if (!paused && allowCheck) {
          const suppress = Date.now() < ambientSuppressUntilMs ? ambientSuppressFloor : 0;
          const threshold = nativeMic ? 0.001 : wall
            ? Math.max(0.003, Math.min(0.016, roomFloor || noiseFloor * 2.2))
            : Math.max(0.018, noiseFloor * 2.2, suppress);
          if (wall && silenceFrames >= 35) {
            if (gateRms <= threshold) return;
            resetWindow();
          }
          if (nativeMic && !totalSamples) {
            if (gateRms <= threshold) {
              if (lead.length === 10) lead.shift();
              lead.push(frame);
              return;
            }
            for (const piece of lead) {
              chunks.push(piece);
              levels.push(0);
              totalSamples += 320;
            }
            lead.length = 0;
          }
          // A delayed transcript can cost 700 ms of voiced input. Keep 180 ms
          // of tail and defer eviction through the rest of this short pause.
          // If speech resumes, slide back to the latest contiguous window.
          const slack = nativeMic && gateRms <= threshold ? Math.max(0, silenceFrames + 1 - 9) : 0;
          const capacity = windowSamples + slack * 320;
          while (wall && totalSamples >= capacity) {
            // Slide through long sentences. Only keep levels for the frames still present.
            chunks.shift();
            totalSamples -= 320;
            const dropped = levels.shift();
            if (dropped) {
              activeFrames--;
              if (dropped === burstPeakRms) burstPeakRms = Math.max(...levels);
              if (dropped === lowActive) lowActive = Math.min(...levels.filter(Boolean));
            }
          }
          if (wall && (totalSamples || gateRms > threshold)) levels.push(gateRms > threshold ? gateRms : 0);
          if (gateRms > threshold) {
            activeFrames++;
            lowActive = Math.min(lowActive, gateRms);
            silenceFrames = 0;
            if (gateRms > burstPeakRms) burstPeakRms = gateRms;
            if (totalSamples < capacity) { chunks.push(frame); totalSamples += 320; }
          } else {
            // Only track quiet room floor below 0.025 so sustained speech can never latch noiseFloor upward.
            if (gateRms <= 0.025) {
              noiseFloor = noiseFloor * 0.985 + gateRms * 0.015;
            }
            if (totalSamples > 0) {
              silenceFrames++;
              if (totalSamples < capacity) { chunks.push(frame); totalSamples += 320; }
            }
          }
        } else resetWindow();
        // In the room a grinder, footsteps or a closing door can all pass an RMS gate.
        // Silence alone may discard stale audio, never publish a speaker change.
        if (wall) {
          // Give the recognizer the last syllable during the pause. Only
          // the full nine-frame tail can finish a task clip.
          const preview = taskCapture && nativeMic
            ? silenceFrames===2 || (!silenceFrames && (activeFrames===16 || totalSamples%2880===0))
            : totalSamples===16000 || totalSamples===35200;
          if (activeFrames >= 16 && (silenceFrames===9 || preview)) {
            cfg.onPreviewReady?.();
          }
          if (silenceFrames >= 35) {
            // The mic is ahead of the buffered opening. Later room sounds
            // don't belong to the first question still travelling to Realtime.
            if (activeFrames >= 16 && cfg.bufferingOpening?.()) held = openingHeld = true;
            // A delayed final may arrive after a new sound in the room.
            // Preserve a confirmed phrase for this exact input only.
            if (spokenTurn && spokenTurn === cfg.speakerTurn?.()) held = true;
            expireSample();
          }
        } else if (!paused && allowCheck && totalSamples >= 14400 &&
                   (silenceFrames >= 12 || totalSamples >= 28800)) {
          flush(false);
        }
      }
      if (sp) sp.onaudioprocess = (ev) => {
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
          if (!held) resetWindow();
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
              observe(frame, gateRms, paused, allowCheck);
              frame = new Int16Array(320);
              count = 0;
              sumSq = 0;
              hpSumSq = 0;
            }
          }
        }
      };

      if (sp) {
        src.connect(sp);
        sp.connect(zeroGain);
        zeroGain.connect(ctx.destination);
      }
      let stopCold;
      if (coldTap && wall && ownsCtx && ctx.audioWorklet && typeof AudioWorkletNode !== 'undefined') {
        stopCold = window.evaColdTapCapture?.(ctx, src, zeroGain, sp, (pcm, rms) => {
          if (stopped) return;
          const paused = Boolean(cfg.isPaused?.());
          let power = 0;
          for (const value of pcm) {
            const s = value / 32768;
            hpOut = .957 * (hpOut + s - hpPrev);
            hpPrev = s;
            power += hpOut * hpOut;
          }
          if (cfg.hasPcmConsumer?.()) cfg.onPcm16Chunk(pcm, rms);
          observe(pcm, Math.sqrt(power / pcm.length), paused, true);
        });
      }
      return {
        feed: shared ? (frame, rms, roomFloor) => {
          if (!stopped) observe(frame, rms, Boolean(cfg.isPaused?.()), true, roomFloor);
        } : null,
        beginTurn() {
          if (!wall) return;
          if ((held && !openingHeld) || (spokenTurn && spokenTurn !== cfg.speakerTurn?.())) resetWindow();
          openingHeld = false;
        },
        noteWords() {
          if (!nativeMic || stopped || held || !activeFrames) return;
          spokenTurn = cfg.speakerTurn?.();
          if (spokenTurn && silenceFrames >= 35) held = true;
        },
        holdTurn() {
          if (!wall || stopped || !totalSamples) return;
          held = true;
          expireSample();
        },
        sampleStatus: () => sampleStatus,
        captureId: () => captureId,
        discardTurn() { if (wall) resetWindow(); },
        taskCapture(enabled) { taskCapture=enabled; },
        flush(force, binding) { return flush(force !== false,binding); },
        getPendingPromise() { return pendingPromise; },
        finishTurn() {
          if (stopped || !wall) return;
          resetWindow();
          clearTimeout(labelExpiry);
          activeAbort?.abort();
          pendingPromise = null;
          inFlight = false;
          cfg.onUnverified?.();
        },
        previewPcm() {
          if (!wall || stopped || totalSamples<(taskCapture ? 5120 : 8000) || activeFrames<12 || totalSamples>=windowSamples) return null;
          const frames=chunks.slice(), samples=totalSamples;
          return {quiet:silenceFrames>=9, samples, captureId, voiceEnd:samples-silenceFrames*320,
            get pcm(){return pcm16ChunksToBase64(frames,samples);},
            from(offset){return pcm16ChunksToBase64(frames.slice(offset/320),samples-offset);}};
        },
        captureContext: ctx,
        stop() {
          if (stopped) return;
          stopped = true;
          resetWindow();
          clearTimeout(labelExpiry);
          if (activeAbort) { try { activeAbort.abort(); } catch (_e) {} activeAbort = null; }
          stopCold?.();
          if (sp) sp.onaudioprocess = null;
          try { sp?.disconnect(); } catch (_e) {}
          try { src?.disconnect(); } catch (_e) {}
          try { zeroGain?.disconnect(); } catch (_e) {}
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

  // Keep native playback and mute authoritative. Prepare the wall's audio clock
  // during negotiation, or reuse the Stage clock already driving its analyser.
  const WEBRTC_VOCAL_BOOST_GAIN = 2.35;
  let sharedWebRtcBoostCtx = null;
  let peakCurve = null;

  window.prepareEvaSpeechAudio = function prepareEvaSpeechAudio() {
    // UniFi uses Android call volume. Keep the receiver on the native WebRTC
    // clock instead of running a second stream through a WebAudio destination.
    if (window.EvaDisplayNative) return null;
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!sharedWebRtcBoostCtx || sharedWebRtcBoostCtx.state === 'closed') {
        if (typeof AC !== 'function') return null;
        sharedWebRtcBoostCtx = new AC({ latencyHint: 'interactive' });
      }
      const ctx = sharedWebRtcBoostCtx;
      if (ctx.state === 'suspended') ctx.resume().catch(() => {});
      return ctx;
    } catch (_e) { return null; }
  };

  function speechPeakCurve() {
    if (!peakCurve) {
      // The compressor can pass short transients above full scale. Keep speech
      // below the knee linear, with a smooth slope to zero at +/- 0.95.
      peakCurve = Float32Array.from({ length: 2049 }, (_, i) => {
        const sample = i / 1024 - 1;
        const excess = Math.max(0, Math.abs(sample) - 0.85);
        return sample - Math.sign(sample) * excess ** 3 / (3 * 0.15 ** 2);
      });
    }
    return peakCurve;
  }

  // The WebRTC stream and a returned media file are inputs, never two
  // audible players. Both feed the same mono speech bus and limiter. The
  // microphone's MediaStreamDestination is deliberately not connected here.
  // A wall answer uses the same device clock, limiter and speaker as direct
  // dialogue. Keep decoded samples out of the microphone's WebRTC sender.
  window.evaBrowserPcm = output => wallPcm(output.context,output,()=>{});
  function wallPcm(ctx,level,release,buffered=false) {
    const active=new Set();
    let next=0, stopped=false, sealed=false, finish, heard=false;
    const drained=new Promise(resolve=>finish=resolve);
    function stop() {
      if (stopped) return;
      stopped=true;
      for (const n of active) {
        n.onended=null;
        n.stop();
        n.disconnect();
      }
      active.clear();
      release();
      finish(false);
    }
    return {
      disconnect:stop,
      append(bytes, onPlayed, lead=.085) {
        if (stopped || sealed || !bytes.length || bytes.length%2 || bytes.length>3840)
          throw Error('Invalid wall packet');
        const buf=ctx.createBuffer(1,bytes.length/2,24000);
        const channel=buf.getChannelData(0), view=new DataView(bytes.buffer,bytes.byteOffset,bytes.byteLength);
        for (let i=0;i<channel.length;i++) channel[i]=view.getInt16(2*i,true)/32768;
        const voiced=!heard && channel.some(x=>Math.abs(x)>0.001);
        const node=ctx.createBufferSource();
        node.buffer=buf;
        node.connect(level);
        node.onended=()=>{
          active.delete(node);
          node.disconnect();
          if (!stopped && !heard && voiced) { heard=true; onPlayed?.(); }
          if (sealed && !active.size) finish(!stopped && heard);
        };
        active.add(node);
        // Buffer the opening once. A late packet resumes at the next audio
        // quantum without adding another full startup delay to the sentence.
        const now=ctx.currentTime;
        if (!next) next=now+Math.max(128/(ctx.sampleRate || 24000), buffered ? 0 : lead);
        else if (next<now) next=now+128/(ctx.sampleRate || 24000);
        node.start(next);
        next+=buf.duration;
      },
      drain() {
        sealed=true;
        if (!active.size) finish(!stopped && heard);
        return drained;
      }
    };
  }

  function wallSpeaker(ctx,stream,signal,tap,mic) {
    if (!ctx || ctx.state==='closed' || !ctx.createMediaElementSource) return null;
    const nodes=[];
    const keep=node=>{nodes.push(node);return node;};
    const release=()=>{ for (const n of nodes.splice(0)) n.disconnect(); };
    try {
      let remote;
      function attach(input) {
        if (!input || remote || signal.aborted) return;
        remote=keep(ctx.createMediaStreamSource(input));
        remote.connect(direct);
      }
      const direct=keep(ctx.createGain()), level=keep(ctx.createGain());
      const compressor=keep(ctx.createDynamicsCompressor()), limiter=keep(ctx.createWaveShaper());
      direct.gain.value=0;
      level.channelCountMode='explicit';
      level.channelCount=1;
      level.gain.value=WEBRTC_VOCAL_BOOST_GAIN;
      compressor.threshold.value=-24;
      compressor.knee.value=10;
      compressor.ratio.value=5;
      compressor.attack.value=0.004;
      compressor.release.value=0.16;
      limiter.curve=speechPeakCurve();
      attach(stream);
      direct.connect(level);
      level.connect(compressor);
      compressor.connect(limiter);
      limiter.connect(ctx.destination);
      if (tap) limiter.connect(tap);
      let file, meter, poll;
      // Measure the actual output bus against capture time, including the
      // startup queue. Only the elapsed milliseconds leave this device.
      function measure(timing) {
        clearTimeout(poll);
        const end=mic?.lastVoice;
        if (!timing || timing.onset_ms!==undefined || !end || !ctx.createAnalyser) return;
        timing.uplink_ms=mic.lag;
        if (!meter) {
          meter=keep(ctx.createAnalyser());
          meter.fftSize=1024;
          limiter.connect(meter);
        }
        const frame=new Float32Array(meter.fftSize);
        const until=Date.now()+3500;
        function sample() {
          if (signal.aborted || Date.now()>until) return;
          meter.getFloatTimeDomainData(frame);
          if (frame.some(x=>Math.abs(x)>0.004)) {
            timing.onset_ms=Math.max(0,Math.round(Date.now()-end));
            timing.first_onset_ms ??= timing.onset_ms;
            timing.first_uplink_ms ??= timing.uplink_ms;
          }
          else poll=setTimeout(sample,16);
        }
        poll=setTimeout(sample,16);
      }
      signal.addEventListener('abort',()=>{
        clearTimeout(poll);
        direct.gain.value=0;
        file?.disconnect();
        file=null;
        release();
      },{once:true});
      return {
        attach,
        wake() {
          if (!signal.aborted && (ctx.state==='suspended' || ctx.state==='interrupted'))
            return ctx.resume();
        },
        gate(open,timing) {
          if (open) this.wake()?.catch(()=>{});
          if (open && !direct.gain.value) measure(timing);
          if (!open) clearTimeout(poll);
          direct.gain.value=open && !file && !signal.aborted ? 1 : 0;
        },
        pcm(timing,buffered) {
          if (signal.aborted || ctx.state!=='running') return null;
          measure(timing);
          direct.gain.value=0;
          file?.disconnect();
          const player=wallPcm(ctx,level,()=>{ if (file===player) file=null; },buffered);
          file=player;
          return player;
        },
        read(audio) {
          direct.gain.value=0;
          const source=ctx.createMediaElementSource(audio);
          file?.disconnect();
          file=source;
          source.connect(level);
          return ()=>{
            if (file===source) { source.disconnect(); file=null; }
          };
        }
      };
    } catch (_) {
      release();
      return null;
    }
  }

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
    try { if (g.limiter) g.limiter.disconnect(); } catch (_e) {}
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

  window.applyEvaSpeechVolume = function applyEvaSpeechVolume(audioEl, mode, stream, stageCtx) {
    if (!audioEl) return;
    try { audioEl.volume = 1.0; } catch (_e) {}
    if (mode !== 'webrtc') {
      cleanupEvaBoostGraph(audioEl);
      return;
    }
    const rawStream = stream || audioEl.srcObject;
    const existing = audioEl._evaBoostGraph;
    if (existing && (existing.rawStream === rawStream || existing.outStream === rawStream)
        && audioEl.srcObject === existing.outStream) return;
    cleanupEvaBoostGraph(audioEl);

    function useRaw() {
      if (audioEl.srcObject !== rawStream) audioEl.srcObject = rawStream;
    }
    const track = rawStream?.getAudioTracks?.()[0];
    const ctx = track && (stageCtx || window.prepareEvaSpeechAudio());
    if (!ctx || !ctx.createMediaStreamSource || !ctx.createMediaStreamDestination
        || !ctx.createGain || (!ctx.createDynamicsCompressor && !ctx.createWaveShaper)) {
      useRaw();
      return;
    }

    // One attachment and one play() by the caller. Never switch sinks in
    // mid-sentence after an autoplay restriction or delayed context resume.
    const graph = { rawStream, outStream: rawStream, track };
    audioEl._evaBoostGraph = graph;
    graph.onEnded = () => {
      if (audioEl._evaBoostGraph === graph) cleanupEvaBoostGraph(audioEl);
    };
    try {
      track.addEventListener?.('ended', graph.onEnded, { once: true });
      if (ctx.state !== 'running') {
        useRaw();
        graph.unlock = () => {
          graph.unlock = null;
          if (audioEl._evaBoostGraph === graph && ctx.state === 'suspended') ctx.resume().catch(() => {});
        };
        document.addEventListener('pointerdown', graph.unlock, { once: true });
        return;
      }
      graph.src = ctx.createMediaStreamSource(rawStream);
      graph.dest = ctx.createMediaStreamDestination();
      graph.gain = ctx.createGain();
      graph.gain.gain.value = WEBRTC_VOCAL_BOOST_GAIN;
      graph.src.connect(graph.gain);
      let tail = graph.gain;
      if (ctx.createDynamicsCompressor) {
        const comp = graph.comp = ctx.createDynamicsCompressor();
        comp.threshold.value = -8;
        comp.knee.value = 8;
        comp.ratio.value = 12;
        comp.attack.value = 0.003;
        comp.release.value = 0.1;
        tail.connect(comp);
        tail = comp;
      }
      if (ctx.createWaveShaper) {
        graph.limiter = ctx.createWaveShaper();
        graph.limiter.curve = speechPeakCurve();
        tail.connect(graph.limiter);
        tail = graph.limiter;
      }
      tail.connect(graph.dest);
      // A muted input element keeps Chromium pumping the remote track.
      const sink = graph.sinkEl = document.createElement('audio');
      sink.muted = true;
      sink.autoplay = true;
      sink.playsInline = true;
      sink.srcObject = rawStream;
      sink.play().catch(() => {});
      graph.outStream = graph.dest.stream;
      audioEl.srcObject = graph.outStream;
    } catch (_e) {
      cleanupEvaBoostGraph(audioEl);
      useRaw();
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
      core_voice: 1, for_live_call: cfg.forLiveCall !== false
    };
    if (cfg.forLiveCall===true && !cfg.readFor) payload.direct_dialogue=true;
    if (payload.direct_dialogue && cfg.bindSpeakerTurn) payload.bind_speaker_turn=true;
    if (payload.bind_speaker_turn && window.EvaDisplayNative) {
      payload.display_audio=true;
      if (window.evaNativeMic && typeof ReadableStream==='function' && typeof TextDecoder==='function') {
        payload.display_pcm=true;
        payload.task_playback_proof=true;
      }
    }
    if (cfg.localPreview && payload.for_live_call && !cfg.readFor) payload.local_preview=true;
    if (cfg.readFor) {
      payload.media = 'render';
      if (cfg.tail) payload.tail=true;
      payload.session_id = cfg.readFor.session_id;
      payload.turn_token = cfg.readFor.turn_token;
    }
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

  // Offline escape for a standalone goodbye when no model reply is available.
  window.evaConversationPause = function (user, reply = '') {
    const clean = text => String(text || '').toLowerCase().normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9]+/g, ' ').trim();
    const words = clean(user);
    const closing = text => {
      if (text === 'dag eva' || !text || text.length > 120) return false;
      const rest = text.replace(/^(?:(?:he|hey|eva|nou|oke|ok|prima|top|goed|helemaal goed|perfect|super|dan|is goed) )+/, '');
      const part = /^(?:(?:heel erg |heel |hartelijk |erg )?bedankt(?: voor (?:je |de |alle )?(?:hulp|uitleg|moeite|info))?|(?:heel )?(?:erg )?dank(?: je| u|je|u)?(?: ?wel)?|thanks|merci|doei ?doei|doei|doeg|dag|daag|houdoe|tot (?:zo|straks|ziens|later|morgen|de volgende keer)|slaap lekker|welterusten|fijne (?:dag|avond)|dat was (?:het|alles)(?: voor nu)?|meer niet|klaar voor nu|(?:we )?sluiten (?:nu )?(?:het |dit |ons |de )?(?:gesprek|sessie)(?: af)?|(?:sluit|stop|beeindig|verlaat) (?:nu |maar )?(?:het |dit |ons |de )?(?:gesprek|sessie|verbinding)(?: (?:nu |maar )?af)?|(?:gesprek|sessie) (?:af)?sluiten|hang (?:maar )?op|ophangen)(?= |$)/;
      let tail = rest;
      for (let i=0; i<5; i++) {
        const match = part.exec(tail);
        if (!match) return false;
        tail = tail.slice(match[0].length).trim().replace(/^(?:(?:eva|hoor|he|nog|en)(?: |$))+/, '');
        if (!tail) return true;
      }
      return false;
    };
    if (closing(words) || (!words && closing(clean(reply)))) return 'close';
    return null;
  };

  // A delayed finish for a reply interrupted by the next speaker must not
  // consume the new utterance, clear its pending work, or end the current session.
  window.evaStaleReply = function (sess, ev, endSpeakerTurn) {
    // Both screens pass their parsed event here before reading transcript deltas.
    // V3 puts the fragment on item.text. Its item.id identifies a chunk, not a turn.
    if ((ev.type === 'input_transcript.added' || ev.type === 'output_transcript.added') &&
        !ev.delta && !ev.transcript && !ev.text && typeof ev.item?.text === 'string') ev.delta = ev.item.text;
    const role = ev.turn?.role, id = ev.turn?.id || ev.turn_id;
    const userStart = role === 'user' && ev.type === 'turn.created' || ev.type==='turn.interrupted';
    const words = ev.type === 'input_transcript.added' && String(ev.transcript || ev.delta || ev.text || '').trim();
    if (endSpeakerTurn && sess.answerOpen && !sess.speakerReleased && (userStart || words)) {
      sess.speakerReleased = true;
      endSpeakerTurn();
    }
    if (userStart) {
      if (sess.answerOpen) sess.interruptedAnswer = true;
      sess.answerOpen = false;
    }
    if (role === 'assistant' && ev.type === 'turn.created') {
      sess.interruptedAnswer = false;
      sess.speakerReleased = false;
      sess.answerId = id;
      sess.answerOpen = true;
    }
    if ((role === 'assistant' && ev.type === 'turn.done') || ev.type === 'output_transcript.added') {
      if (sess.interruptedAnswer || (id && sess.answerId && id !== sess.answerId) ||
          (id && id === sess.lastFinishedId)) return true;
      if (ev.type === 'turn.done') {
        sess.lastFinishedId = id;
        sess.answerId = null;
        sess.answerOpen = false;
      }
    }
    return false;
  };

  // Codex v3 emits the model's spoken decision as a normal final turn.
  // Never infer a decision from an input fragment, a quoted line or a partial reply.
  window.evaFinishExchange = function (sess, user, reply) {
    const text = String(reply || '').trim();
    const last = text.split(/[.!…\n]/).map(s => s.trim()).filter(Boolean).pop() || '';
    const signoff = /^(?:(?:nou|ja|jij ook|oke|helemaal goed|prima|dank je(?: wel)?|graag gedaan|is goed)[, ]+)*(?:tot (?:zo|straks|later|morgen|ziens|de volgende keer|gauw|snel)|doei(?: ?doei)?|doeg|houdoe|slaap lekker|welterusten|(?:een |nog een )?fijne (?:dag|avond|nacht|middag|ochtend|week|reis|vakantie)|(?:een )?fijn weekend|eet smakelijk|ik sluit (?:nu |het gesprek )?af)(?: (?:nog|hoor|alvast|verder|straks|he))?$/i;
    const final = last.normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/[, ]+$/, '');
    const goodbye = !/[?"“”‘’«»]/.test(last) && (signoff.test(final) ||
      final.split(/, +/).every(part => signoff.test(part)));
    const explicit = window.evaConversationPause(user) === 'close';
    const stop = explicit && /\b(?:ophangen|hang|gesprek|sessie|verbinding|sluiten)\b/i.test(user);
    const acknowledged = /^(?:graag gedaan|geen dank|geen probleem|is goed|prima|helemaal goed|jij ook|insgelijks|ok[eé])[\s.!]*$/i.test(text);
    sess.pause = stop || goodbye || (explicit && (!text || acknowledged)) ? 'close' : null;
    sess.lastDecision = sess.pause || 'open';
  };

  window.evaCancelClosure = function (sess) {
    if (sess) sess.pause = null;
  };

  // Allow the other speaker to interrupt a sign-off. Otherwise keep only
  // a privacy ceiling for silence and the separate startup and work guards.
  window.evaFollowupMs = (sess, busy, waiting, initial) => {
    if (busy) return 120000;
    if (waiting) return sess.pause === 'close' ? 8000 : 65000;
    return sess.pause === 'close' ? 2500 : initial ?? 120000;
  };

  // Only counters and fixed status codes leave the device, on the existing stop request.
  window.evaWatchWallCall = function (sess) {
    const started = Date.now(), pc = sess.pc;
    const localWake = sess.postWakeCap?.localWake === true;
    let sampling = false, finished = false, last = started, metrics = {}, energy;
    return {
      async sample() {
        if (finished || sampling || !pc.getStats || Date.now() - last < (sess.pause === 'close' ? 400 : 4000)) return;
        last = Date.now();
        sampling = true;
        try {
          const report = await pc.getStats();
          report.forEach(item => {
            if ((item.kind || item.mediaType) !== 'audio') return;
            if (item.type === 'inbound-rtp') {
              // A final transcript may precede the end of audible WebRTC playback.
              // Observe the existing counter, without opening another audio graph.
              if (Number.isFinite(item.totalAudioEnergy)) {
                if (energy !== undefined && item.totalAudioEnergy > energy + 0.000001)
                  sess.lastPlaybackMs = Date.now();
                energy = item.totalAudioEnergy;
              }
              metrics.received = item.packetsReceived;
              metrics.lost = item.packetsLost;
              metrics.concealed = item.concealedSamples;
              if (Number.isFinite(item.jitter)) metrics.jitter_ms = Math.round(item.jitter * 1000);
            } else if (item.type === 'remote-inbound-rtp') metrics.up_lost = item.packetsLost;
            else if (item.type === 'outbound-rtp') metrics.sent = item.packetsSent;
          });
        } catch (_ignored) {
          // A WebView without RTC stats still has a close reason.
        } finally { sampling = false; }
      },
      finish(reason) {
        finished = true;
        return {...metrics, ...pc.evaTiming, ...pc.evaDelivery, ...pc.evaLiveStats, reason, duration_ms:Date.now()-started, ready:Boolean(sess.ready),
          provider:Boolean(sess.providerStarted), opening:Boolean(sess.postWakeCap),
          input:Boolean(sess.userSpeaking), waiting:Boolean(sess.awaitingAssistantReply),
          local_wake:localWake, opening_sent:Boolean(sess.openingSent),
          user_turn:Boolean(sess.sawUserTurn), early_reply:Boolean(sess.earlyReply),
          answer:Boolean(sess.hasAssistantSpoken), peer:pc.connectionState};
      }
    };
  };

  window.evaStopRealtimeSession = function evaStopRealtimeSession(sessionId, useBeacon, fetchImpl, health) {
    if (!sessionId) return;
    const body = JSON.stringify({ session_id: sessionId, wall_health: health });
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
    if (!noteText || dc?.evaDirect) return false;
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

// Only negotiated public dialogue may play the microphone peer. A separate
// microphone-free reader plays Core results after checking the transcript.
(function () {
  const clean = s => String(s || '').normalize('NFC').trim().replace(/\s+/gu, ' ');
  // A requested document is separate from captions. Only a response to this
  // admitted turn can publish plain text. Never interpret retrieved HTML or links.
  function showDocument(title, text) {
    if (window.evaWallPrivate || typeof document==='undefined' || document.hidden || !document.body ||
        typeof text!=='string' || !text.trim() || text.length>12000) return false;
    window.evaCloseDocument?.();
    const sheet=document.createElement('section');
    sheet.id='eva-wall-document';
    sheet.setAttribute('role','dialog');
    sheet.setAttribute('aria-modal','true');
    sheet.setAttribute('aria-label',title);
    sheet.style.cssText='position:fixed;top:0;left:0;right:0;bottom:0;z-index:9999;box-sizing:border-box;display:flex;flex-direction:column;background:#06242c;color:#f0fffc;font-family:inherit;overflow:hidden;padding:0 5vw;';
    const heading=document.createElement('header'), close=document.createElement('button');
    heading.style.cssText='display:flex;align-items:center;justify-content:space-between;font-size:clamp(20px,2.1vw,38px);font-weight:650;gap:24px;padding:3vh 0;border-bottom:1px solid #336069;flex:none;overflow-wrap:anywhere;line-height:1.2';
    heading.textContent=title;
    close.type='button';
    close.className='btn'; close.textContent='✕  Sluiten';
    close.style.cssText='flex:none;padding:14px 22px;min-height:54px;border-radius:28px;border:1px solid #62edda;background:#62edda;color:#073338;font-size:19px;font-weight:650;cursor:pointer;';
    heading.appendChild(close);
    const body=document.createElement('article');
    const short=text.trim().length<100 && !text.trim().includes('\n');
    body.style.cssText='flex:1;min-height:0;overflow-y:auto;overscroll-behavior:contain;touch-action:pan-y;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5;padding:4vh 1vw 8vh;box-sizing:border-box;font-size:clamp(20px,1.8vw,32px);';
    if (short) body.style.cssText+='font-size:clamp(36px,5vw,92px);font-weight:600;line-height:1.2;display:grid;align-items:safe center;text-align:center;';
    body.textContent=text;
    sheet.append(heading,body);
    const previous=document.activeElement;
    document.body.appendChild(sheet);
    let timer,closed=false;
    const extend=()=>{clearTimeout(timer);timer=setTimeout(clear,120000);};
    function key(e) {
      if(e.key==='Escape'){ e.preventDefault(); clear(); }
      else if(e.key==='Tab'){ e.preventDefault(); close.focus(); }
    }
    function clear() {
      if (closed) return;
      closed=true;
      clearTimeout(timer);
      sheet.remove();
      window.removeEventListener('pagehide',clear);
      window.removeEventListener('school:locked',clear);
      document.removeEventListener('visibilitychange',clear);
      document.removeEventListener('keydown',key);
      if (window.evaCloseDocument===clear) window.evaCloseDocument=null;
      if (previous?.isConnected && !document.hidden) previous.focus?.({preventScroll:true});
    }
    close.onclick=window.evaCloseDocument=clear;
    window.addEventListener('pagehide',clear);
    window.addEventListener('school:locked',clear);
    document.addEventListener('visibilitychange',clear);
    document.addEventListener('keydown',key);
    body.onscroll=extend;
    extend();
    if (!body.getClientRects().length || !body.clientHeight) {clear();return false;}
    close.focus?.({preventScroll:true});
    return true;
  }
  window.evaCalendarSpan = function(ev) {
    const end=Date.parse(ev.end_exclusive);
    return end-Date.parse(ev.date)>86400000 ? ev.date+' t/m '+new Date(end-86400000).toISOString().slice(0,10) : ev.date;
  };
  function wantsDocument(words) {
    if (/\b(?:niet|geen|nooit|zonder|stop|verberg|sluit|verwijder|verkeerd|nergens|waarom)\b/i.test(words)) return false;
    const s=words.toLowerCase().replace(/\s+/g,'');
    if (/(?:scherm.{0,15}(?:crash|uitval|kapot)|(?:helderheid|volume|uitzetten|donkerder|nietstonen))/.test(s)) return false;
    return /(?:laat|laten).{0,180}zien|(?:kunje|wilje|kanje|wouje|zouje).{0,180}tonen|^(?:(?:hé|hey)?eva[,!.]?)?toon(?:me|mij|de|het|die|dat|dit|een|mijn|ons|op)|(?:zet|plaats|open|toon|breng|haal|wil|mag|kan|kun|gooi|projecteer|geef|laat).{0,180}(?:op(?:het|mijn|dit|je|m'n|dat)?(?:wand)?scherm|inbeeld|naarvoren|schermvullend|fullscreen)|^(?:graag)?(?:die|dat|dit|het|de).{0,100}(?:op(?:het|dit)(?:wand)?scherm|fullscreen|inbeeld)[.!?]*$/.test(s);
  }

  function sameScript(wanted, actual) {
    // Do not discard numbers, negation, signs, separators, or words.
    const normalize = s => clean(s).toLowerCase().replace(/[.!?…]+$/u, '').trim();
    return !!normalize(wanted) && normalize(wanted) === normalize(actual);
  }
  window.evaSameScript = sameScript;

  function speechGroups(text) {
    // Don't add starts inside quoted speech, numbers, abbreviations, or
    // short answers. Leave the second read an estimated three seconds of
    // headroom so the same reader can prepare it during playback.
    const words = text.split(' ');
    if (words.length >= 17 && !/["“”«»]/u.test(text)) {
      for (let i=Math.ceil((words.length+9)/2);i<=words.length-3;i++) {
        if (/[\p{Ll}]{3,}[.!?]$/u.test(words[i-1]) && /^\p{Lu}/u.test(words[i]))
          return [words.slice(0,i).join(' '), words.slice(i).join(' ')];
      }
    }
    return [text];
  }

  // A second, short-lived reader is only useful for balanced sentences
  // where serial preparation would otherwise leave a long silence.
  function concurrentParts(text) {
    const words=text.split(' ');
    if (words.length<14 || /["“”«»]/u.test(text)) return null;
    const floor=Math.max(7,Math.ceil(words.length*0.46));
    const ceiling=Math.min(words.length-5,Math.ceil((words.length+9)/2)-1);
    for (let i=floor;i<=ceiling;i++) {
      if (!/[\p{Ll}]{3,}[.!?]$/u.test(words[i-1]) || !/^\p{Lu}/u.test(words[i])) continue;
      const head=words.slice(0,i).join(' '), tail=words.slice(i).join(' ');
      if (head.length>=0.83*tail.length && tail.length>=24) return [head,tail];
    }
    return null;
  }

  function directEvent(data, dc, m) {
    if (data.protocol !== 'openai_realtime') return m;
    const type = m.type;
    if (type === 'session.created') {
      dc.send(JSON.stringify(m.session?.audio ? data.session_update_ga : data.session_update_beta));
    }
    if (type === 'session.updated') return {type:'session.started'};
    if (type === 'input_audio_buffer.speech_started') return {type:'turn.created',turn:{role:'user',id:m.item_id}};
    if (type === 'conversation.item.input_audio_transcription.completed')
      return {type:'turn.done',turn:{role:'user',id:m.item_id,transcript:m.transcript}};
    if (type === 'response.created') return {type:'turn.created',turn:{role:'assistant',id:m.response?.id}};
    if (['response.output_audio_transcript.delta','response.audio_transcript.delta'].includes(type))
      return {type:'output_transcript.added',delta:m.delta};
    if (type === 'response.done') {
      const out = m.response?.output;
      const transcript = m.response?.status === 'completed' && out?.length === 1 &&
        out[0].content?.length === 1 ? out[0].content[0].transcript : '';
      return {type:'turn.done',turn:{role:'assistant',id:m.response?.id,transcript}};
    }
    return m;
  }

  async function openReader(data, ctx, signal, existing, tail=false) {
    const peer = existing?.pc || new RTCPeerConnection({iceServers: []});
    const dc = existing?.dc || peer.createDataChannel('oai-events');
    const silent = ctx.createMediaStreamDestination();
    // Chromium only pulls the remote track reliably with an attached media
    // element. This detached element stays muted, even during verification.
    const muted = new Audio();
    muted.muted = true;
    const clock = ctx.createConstantSource();
    clock.offset.value = 0;
    clock.connect(silent);
    if (!existing) clock.start();
    if (!existing) peer.addTrack(silent.stream.getAudioTracks()[0], silent.stream);
    let id, capture, input, pending, disposed = false;
    function close() {
      if (disposed) return;
      disposed = true;
      signal.removeEventListener('abort',close);
      if (id) window.evaStopRealtimeSession(id, false);
      if (pending) pending.finish(null);
      if (capture) { capture.onaudioprocess = null; capture.disconnect(); }
      muted.pause(); muted.srcObject=null;
      input?.disconnect();
      if (!existing) { clock.stop(); peer.close(); }
      clock.disconnect();
      silent.stream.getAudioTracks().forEach(t=>t.stop?.());
    }
    signal.addEventListener('abort', close, {once:true});
    try {
      const offer = existing ? {ok:true, data} : await window.evaNegotiateWebrtcOffer(peer, {
        endpoint:"/internal/v1/appliance/living/realtime/core/webrtc", signal, forLiveCall:false, readFor:data, tail, model:data.model, voice:data.voice
      });
      id = existing ? null : offer.data?.session_id;
      if (disposed && id) window.evaStopRealtimeSession(id, false);
      if (disposed || !offer.ok || (!existing && (offer.data.media !== 'render' || !id))) throw Error('reader');
      peer.ontrack = ev => {
        if (input || disposed || ev.track.kind !== 'audio') return;
        // A sink is needed for remote WebRTC playout on Chromium. Only zeros
        // flow to the destination while a candidate is being assembled.
        muted.srcObject = new MediaStream([ev.track]);
        muted.play().catch(()=>{});
        input = ctx.createMediaStreamSource(muted.srcObject);
        capture = ctx.createScriptProcessor(2048, 1, 1);
        capture.onaudioprocess = e => {
          e.outputBuffer.getChannelData(0).fill(0);
          if (!pending) return;
          const frame = e.inputBuffer.getChannelData(0);
          if ((pending.frames.length + 1) * frame.length > ctx.sampleRate * 65) return pending.finish(null);
          pending.frames.push(frame.slice());
        };
        input.connect(capture); capture.connect(ctx.destination);
      };
      const ready = new Promise((resolve,reject) => {
        const timer = setTimeout(() => reject(Error('reader timeout')), 9000);
        dc.onmessage = event => {
          let m;
          try { m = directEvent(offer.data, dc, JSON.parse(event.data)); } catch (_) { return; }
          if (m.type === 'session.started') { clearTimeout(timer); resolve(); return; }
          if (!pending) return;
          if (m.type === 'error' || m.type === 'delegation.created') return pending.finish(null);
          if (m.type === 'output_transcript.added') {
            if (pending.draining) return pending.finish(null);
            pending.fragments += m.item?.text || m.delta || m.transcript || m.text || '';
            if (pending.fragments.length > 16000) pending.finish(null);
            return;
          }
          if (m.type === 'turn.created') {
            if (pending.id || m.turn?.role !== 'assistant' || !m.turn.id) return pending.finish(null);
            pending.id = m.turn.id;
          }
          if (m.type !== 'turn.done') return;
          if (m.turn?.role !== 'assistant' || !pending.id || m.turn.id !== pending.id ||
              !sameScript(pending.text, pending.fragments) || !sameScript(pending.text, m.turn.transcript)) return pending.finish(null);
          // Control messages and RTP are independent. Require a drained tail
          // after the matching final event, including media that arrives late.
          const verified = pending;
          if (verified.draining) return verified.finish(null);
          verified.draining=true;
          const drain = () => {
          if (verified !== pending) return;
          const frames = pending.frames;
          let first = 0, last = frames.length;
          const quiet = f => !f.some(x => Math.abs(x) > 0.0004);
          while (first < last && quiet(frames[first])) first++;
          while (last > first && quiet(frames[last-1])) last--;
          if (last <= first || frames.length-last < 4) {
            if (++verified.waits > 40) return verified.finish(null);
            setTimeout(drain,50);
            return;
          }
          const chunks = frames.slice(Math.max(first-3,0), last+4);
          const buf = ctx.createBuffer(1, chunks.length * chunks[0].length, ctx.sampleRate);
          chunks.forEach((f,i) => buf.copyToChannel(f,0,i*f.length));
          pending.finish(buf);
          };
          // RTP can trail the control message. A reader which has already
          // delivered the quiet tail AND the extra safety margin need not
          // wait for that margin twice. Otherwise preserve the full guard.
          const tail = Math.ceil(ctx.sampleRate * 0.22 / 2048) + 4;
          const frames = verified.frames;
          if (frames.length > tail && frames.slice(-tail).every(f=>!f.some(x=>Math.abs(x)>0.0004)))
            drain();
          else setTimeout(drain,220);
        };
      });
      if (existing) await ready;
      else await Promise.all([peer.setRemoteDescription({type:'answer',sdp:offer.data.answer_sdp}),ready]);
      return {
        close,
        render(text) {
          if (disposed || pending || dc.readyState !== 'open') return Promise.resolve(null);
          return new Promise(resolve => {
            const timer = setTimeout(() => pending?.finish(null), Math.min(70000, 8000+text.length*135));
            pending = {text, fragments:'', frames:[], waits:0, finish(buf) { clearTimeout(timer); pending=null; resolve(buf); }};
            if (offer.data.protocol === 'openai_realtime') {
              dc.send(JSON.stringify({type:'response.create',response:{instructions:
                'Read only this script once, verbatim: ' + JSON.stringify(text)}}));
              return;
            }
            const send = (channel,words) => dc.send(JSON.stringify({type:'session.context.append',
              channel, content:[{type:'input_text',text:words}]}));
            send('commentary', 'Spreek exact uit: ' + JSON.stringify(text));
            send('speakable', text);
          });
        }
      };
    } catch (e) { close(); throw e; }
  }

  // Only public conversation can be heard from this peer. The Core reader
  // has its own output and its script never enters the shared conversation.
  function displayAudio(pc,sink,signal,offload) {
    // Android may still have decoded samples queued after disabling RTP.
    // Close the actual output too, including a boosted MediaStream sink.
    const element=offload && window.document?.getElementById?.('wall-rt-audio');
    let remote, attached, enabled=false, outputGain, speaker;
    function attach(ev) {
      if (!ev || signal.aborted || attached===ev.track) return;
      attached=ev.track;
      sink.call(pc,ev);
    }
    function gate(open) {
      enabled=open;
      if (!remote) return;
      if (open) attach(remote);
      if (element && element._evaVoiceTrack===remote.track) {
        // Keep Chromium consuming RTP without giving it a second speaker.
        element.muted=!!speaker || !open;
        speaker?.gate(open,pc.evaTiming);
        const graph=element._evaBoostGraph;
        if (graph?.track===remote.track && graph.gain) {
          outputGain ??= graph.gain.gain.value;
          graph.gain.gain.value=open ? outputGain : 0;
        }
      }
      remote.track.enabled=open;
    }
    pc.ontrack=ev=>{
      if (signal.aborted || remote || ev.track.kind!=='audio') return;
      remote=ev;
      // Attach once, with the input already silent. The host ontrack
      // callback unmutes its element, so gate the sink AFTER that callback.
      ev.track.enabled=false;
      // Prefer immediate playout on the wall. WebRTC still handles jitter.
      if (offload && ev.receiver && 'jitterBufferTarget' in ev.receiver) {
        try { ev.receiver.jitterBufferTarget=0; } catch { /* Keep the browser default. */ }
      }
      attach(remote);
      if (element) {
        element._evaVoiceTrack=ev.track;
        if (speaker) speaker.attach?.(element.srcObject);
        else speaker=window.evaNativeMic?.speaker?.(element.srcObject,signal);
      }
      gate(enabled);
    };
    signal.addEventListener('abort',()=>gate(false),{once:true});
    gate.readFile=audio=>speaker?.read(audio);
    // A Core answer does not need an incoming RTP track. Bring the existing
    // device clock back up before consuming the single-use speech receipt.
    gate.wake=()=>{
      speaker ||= window.evaNativeMic?.speaker?.(element?.srcObject,signal);
      return speaker?.wake?.();
    };
    gate.readPcm=buffered=>speaker?.pcm?.(pc.evaTiming,buffered) || (!window.evaNativeMic && pc.geminiContext
      ? window.evaBrowserPcm(pc.geminiContext.destination) : null);
    gate.reader=output=>{
      gate(false);
      attach({streams:[output.stream],track:output.stream.getAudioTracks()[0]});
    };
    return gate;
  }

  function dialogueAudio(pc,ctx,output,signal) {
    const gate=ctx.createGain(), muted=new Audio();
    gate.gain.value=0;
    gate.connect(output);
    muted.muted=true;
    let input;
    pc.ontrack=({track,streams})=>{
      if (signal.aborted || input || track.kind!=='audio') return;
      const stream=streams[0] || new MediaStream([track]);
      muted.srcObject=stream;
      muted.play().catch(()=>{});
      input=ctx.createMediaStreamSource(stream);
      input.connect(gate);
    };
    signal.addEventListener('abort',()=>{
      gate.gain.value=0;
      input?.disconnect(); gate.disconnect();
      muted.pause(); muted.srcObject=null;
    },{once:true});
    return enabled=>{gate.gain.value=enabled?1:0;};
  }

  window.evaBindCoreVoice = function (pc,dc,data,onFailure,pcmSource) {
    const sink = pc.ontrack, handle = dc.onmessage;
    pc.ontrack = () => {};
    const passive = data.media === 'script';
    const direct = dc.evaDirect = data.media==='input' && ['codex_v3','gemini_live'].includes(data.protocol) && data.direct_dialogue===true;
    if (!data.session_id || (!passive && (data.media !== 'input' || !data.turn_token))) throw Error('Core voice unavailable');
    const shared = window.prepareEvaSpeechAudio?.();
    const nativeDialogue=direct && (window.EvaDisplayNative || data.protocol==='gemini_live');
    const offload=nativeDialogue && data.display_audio===true;
    const pcmAudio=offload && data.display_pcm===true;
    const streamAudio=pcmAudio || offload && window.MediaSource?.isTypeSupported?.('audio/mpeg') &&
      typeof ReadableStream==='function' && typeof TextDecoder==='function';
    let ctx=shared, output, fileStop;
    function prepareOutput() {
      ctx ||= new AudioContext();
      ctx.resume().catch(()=>{});
      return output ||= ctx.createMediaStreamDestination();
    }
    if (!nativeDialogue) prepareOutput();
    const stop = new AbortController();
    const seen = new Set();
    const speak=!direct ? null : nativeDialogue
      ? displayAudio(pc,sink,stop.signal,offload) : dialogueAudio(pc,ctx,output,stop.signal);
    let question, reader, playing, playedRead, generation=0, inputId='', closed=false, rendering=false;
    let tailTimer, displacedStart, interrupted=false;
    const pastAnswers=new Set();
    const counts=pc.evaDelivery={handoffs:0, no_final:0, submitted:0, core_replies:0, played_replies:0};
    if (data.protocol==='gemini_live') {
      pc.resetLiveTurn=()=>{
        if (closed) return;
        cancel(); candidate=null; inputId='';
        event({type:'turn.interrupted'});
      };
      pc.interruptReader=()=>{ if (fileStop) pc.resetLiveTurn(); };
      pc.delegateLiveTurn=id=>{
        if (!closed && question?.id===id && question.words) {
          counts.handoffs++;
          handoff(question);
        }
      };
    }
    async function incomplete(q) {
      if (!q || q!==question || q.words || closed) return;
      // Retire this ID before asking again. Never use draft words or the
      // provider's proposed action in lieu of a final transcript.
      counts.no_final++;
      seen.add(q.id);
      inputId='';
      silence();
      let notice='Ik miste het einde van je vraag. Wil je die nog eens stellen?';
      if (repeat?.providerId===q.id) {
        const task=repeat, gen=generation;
        const conflict=conflictsWithTask(task);
        repeat=null;
        dropDraft();
        // A fragment can invalidate the early reading, never authorize
        // another action. Ask once without repeating the partial words.
        if (conflict) {
          interruptTask(task);
          if (!task.room) notice='Wil je je vraag met de naam van de opdracht herhalen?';
        } else if (await task.accepted || !live(gen)) return;
      }
      event({type:'turn.done',turn:{role:'user',id:q.id,transcript:''}});
      onFailure?.(notice);
      submit('notice_'+(++typed),notice,true);
    }
    function observeOutput(q) {
      // Voice fragments may lack a turn ID. They show activity but
      // cannot supply a caption. Never start a second spoken answer.
      q.output=true;
      clearTimeout(q.timer);
      q.timer=setTimeout(()=>{
        if (closed || question!==q) return;
        seen.add(q.id);
        silence();
        dropDraft();
        event({type:'turn.done',turn:{role:'assistant',id:q.answer || q.earlyAnswer || 'core_'+q.id,transcript:''}});
        onFailure?.('Het antwoord werd onderbroken. Ik luister weer.');
      },12000);
    }
    function waitForFinal(q) {
      if (!q || q.words || q.output) return;
      clearTimeout(q.timer);
      // Reset on every fragment. This watches a stalled input, not the
      // length of the conversation or the time taken to finish a sentence.
      q.timer=setTimeout(()=>incomplete(q),q.id===acknowledged ? 8000 : 25000);
    }
    function holdSpeaker(id) {
      const local=draft?.id===id && draft.task;
      pc.evaHoldSpeaker?.(id, local?.final && !local.failed ? local.chain : null);
    }
    function silence() {
      if (direct && question) {
        interrupted=true;
        if (question.answer) pastAnswers.add(question.answer);
        for (const m of question.pending || []) if (m.turn?.id) pastAnswers.add(m.turn.id);
      }
      clearTimeout(tailTimer);
      speak?.(false);
      clearTimeout(question?.timer);
      clearTimeout(question?.empty);
      question=null;
    }
    function handoff(q) {
      if (!q || q!==question || !q.words || seen.has(q.id) || closed) return;
      silence();
      submit(q.id,q.words,false,null,q.playedRead);
    }
    // One short synthesized output can be played again in this call.
    // No microphone samples, transcript, storage or cross-call lookup.
    let clip, timer, extra;
    function clearClip() { clearTimeout(timer); clip=null; }
    async function audioKey(text) {
      if (!window.crypto?.subtle) return null;
      try {
        const bytes=new TextEncoder().encode(text);
        const digest=await window.crypto.subtle.digest('SHA-256',bytes);
        return new Uint8Array(digest).join('.');
      } catch (_) { return null; }
    }
    const event = obj => handle.call(dc, {data: JSON.stringify(obj)});
    // A native microphone can start the local reader process before words
    // arrive. Only a public prediction or a handoff can start its connection.
    // Never submit partial speech as a turn, play it, or put it on the dashboard.
    let draft;
    function dropDraft() {
      if (!draft) return;
      clearTimeout(draft.hintTimer);
      clearTimeout(draft.batch);
      draft.abort.abort();
      draft.pending?.abort();
      if (draft.audio) {
        reader?.then(r=>r?.close());
        reader=null;
      }
      draft=null;
    }
    function anticipate(id, delta) {
      if (!(data.prepare_voice || (streamAudio && data.stream_preview)) || data.protocol!=='codex_v3' || !id || id!==inputId ||
          typeof delta!=='string' || seen.has(id) || closed) return;
      const d=draft ||= {id, words:'', count:0, abort:new AbortController()};
      if (d.id!==id || d.audio || d.count>=12 || d.words.length>240) return;
      d.begin=null;
      d.words+=delta.slice(0,241);
      // The local read already owns the reader. Retain the provider's
      // words for conflict detection without preparing another reply.
      if (repeat?.providerId===id) return;
      // Only a hint. The final transcript independently selects the display.
      if (earlyWall && question?.id===id) {
        const visual=wantsDocument(d.words);
        if (wantsCoreRead(d.words)) {
          question.coreRead=true;
          speak(false);
        }
        if (visual && !question.visual) speak(false);
        question.visual=visual;
      }
      if (d.previewComplete) return;
      if (earlyWall && acknowledged!==id && !question?.visual && !question?.coreRead) {
        // Start a bounded batch after the opening words. A short
        // command still flushes immediately on handoff.
        if (!d.batch && /\S\s+\S+\s+\S/u.test(d.words)) d.batch=setTimeout(()=>{
          d.batch=null;
          if (!question?.output) preview(d);
        },400);
      } else {
        clearTimeout(d.batch);
        d.batch=null;
        preview(d);
      }
    }
    async function prepareMuted(d,text,current) {
      if (!current() || d.audio) return;
      const key=clip && await audioKey(text);
      if (!current() || (key && key===clip?.key && Date.now()<clip.until)) return;
      const r=await warm();
      if (!r || !current() || d.audio) return;
      d.text=text;
      d.audio=r.render(text).catch(()=>null);
    }
    // Read only already-buffered PCM during an active call. A late or
    // missing local hint never holds up transcript processing or submission.
    async function audioHint(d) {
      const current=()=>draft===d && (d.early || inputId===d.id) && !closed && !seen.has(d.id);
      const requestId=d.id;
      if (!current() || d.audio || d.localBusy || d.samples>=2 || !data.prepare_audio || !pcmSource) return;
      try {
        const frame=pcmSource();
        const sample=frame?.pcm;
        if (!sample || sample.length===d.sampleSize || (d.samples && !frame.quiet && frame.samples<35200)) return;
        d.samples=(d.samples||0)+1;
        d.sampleSize=sample.length;
        d.localBusy=true;
        const res=await fetch('/internal/v1/appliance/living/realtime/prepare-audio',{
          method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json'},
          signal:d.abort.signal, body:JSON.stringify({session_id:data.session_id,
            turn_token:data.turn_token, turn_id:d.id, pcm:sample})
        });
        if (!res.ok || !current()) return;
        const result=await res.json();
        if (result.turn_id!==requestId || typeof result.text!=='string') return;
        const text=clean(result.text);
        // A trailing word can change the answer. Wait for a pause or the
        // same calculation on a longer sample before occupying the reader.
        if (text && text.length<=240 && (frame.quiet || d.localText===text))
          await prepareMuted(d,text,current);
        d.localText=text;
      } catch (_) { /* Optional local hint. */ }
      finally { d.localBusy=false; }
    }
    async function preview(d) {
      const words=d.words;
      if (words.length>240 || !(earlyWall ? meaningful(words) : /\S\s+\S/u.test(words))) return;
      const current=()=>draft===d && inputId===d.id && !closed && !seen.has(d.id);
      const handoff=earlyWall && (acknowledged===d.id || !!question?.visual || !!question?.coreRead);
      // Leave one of the twelve previews available for a late handoff.
      if (!current() || d.count>=(earlyWall && !handoff ? 11 : 12)) return;
      // The confirmed handoff must not wait for an outstanding draft.
      if (d.pending) {
        if (!handoff || d.handoff) return;
        d.pending.abort();
      }
      const pending=d.pending=new AbortController();
      d.handoff=handoff;
      d.count++;
      try {
        const res=await fetch('/internal/v1/appliance/living/realtime/prepare',{
          method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json'},
          signal:pending.signal, body:JSON.stringify({session_id:data.session_id,
            turn_token:data.turn_token, turn_id:d.id, transcript:words,...(streamAudio ? {stream_audio:true,handoff} : {})})
        });
        if (!res.ok || !current() || pending.signal.aborted) return;
        const result=await res.json();
        if (pending.signal.aborted) return;
        if (result.turn_id===d.id && (handoff || result.preview_complete===true)) d.previewComplete=true;
        const prior=d.last;
        d.last=null;
        if (!current() || result.turn_id!==d.id || typeof result.text!=='string') return;
        const text=clean(result.text);
        if (!text || text.length>240) return;
        // A second, longer prefix can independently confirm the same
        // calculation while the user is still speaking. Ignore punctuation.
        const size=words.match(/[\p{L}\p{N}]+/gu)?.length || 0;
        d.last={text,size};
        if (d.words!==words) return;
        // A trailing qualifier can still change the answer. A handoff is
        // only a timing hint, never a source of words or action authority.
        const begin=()=>prepareMuted(d,text,()=>current() && d.words===words);
        d.begin=begin;
        if (acknowledged===d.id || (prior?.text===text && size>prior.size)) await begin();
      } catch (_) { /* Optional preparation must never delay final submission. */ }
      finally {
        if (d.pending===pending) d.pending=null;
        if (current() && !d.audio && !pending.signal.aborted && (d.words!==words || (earlyWall && !handoff && acknowledged===d.id)))
          anticipate(d.id,'');
      }
    }
    function cancel() {
      // Retire the interrupted input as well as its reply before a new turn takes over.
      if (question) seen.add(question.id);
      playedRead=undefined;
      repeat=null;
      displacedStart=null;
      silence();
      generation++;
      dropDraft();
      extra?.abort(); extra=null;
      fileStop?.();
      if (playing) { playing.stop(); playing.disconnect(); playing=null; }
      if (rendering) { reader?.then(r=>r?.close()); reader=null; rendering=false; }
    }
    function dispose() {
      if (closed) return;
      closed=true; pc.evaTaskCapture?.(false); cancel(); clearClip(); stop.abort();
      output?.stream.getAudioTracks().forEach(t=>t.stop?.());
      if (!shared) ctx?.close().catch(()=>{});
    }
    dc.addEventListener('close', dispose, {once:true});
    pc.addEventListener('connectionstatechange', () => {
      if (['closed','failed'].includes(pc.connectionState)) dispose();
    });
    pc.evaCloseCore = dispose;
    const live = gen => !closed && generation===gen && dc.readyState==='open' && pc.signalingState!=='closed';
    const warm = () => reader ||= (async()=>{
      prepareOutput();
      return openReader(data,ctx,stop.signal, passive ? {pc,dc} : null);
    })().catch(()=>null);
    // A single HTML audio element keeps the native receiver on its original
    // track. MediaSource consumes this turn's response as the packets arrive.
    function playDisplay(id,text,active,timing,elapsed,publicFact,guestReply) {
      fileStop?.();
      speak(false);
      const transfer=new AbortController(), audio=pcmAudio ? null : new Audio();
      return new Promise(resolve=>{
        let finished=false, url, stream, idle, detach, started=false, complete=false, privacy;
        // Last stage reached: 1 request, 2 speaker, 3 reading, 4 drain,
        // 5 complete, 6 interrupted, 7 privacy switch, 8 timeout.
        const stage=code=>{ if (timing && pcmAudio && !finished) timing.playback_code=code; };
        stage(1);
        let guestAtStart=!!window.evaWallPrivate;
        const allowed=()=>{
          const guest=!!window.evaWallPrivate;
          // A guest answer can arrive before the display polls the guest flag.
          // Only that transition is safe. A later return to private mode stops it.
          if (guestReply && guest) guestAtStart=true;
          return publicFact || guestAtStart===guest;
        };
        const finish=ok=>{
          if (finished) return;
          if (ok) stage(5);
          finished=true;
          clearTimeout(privacy);
          clearTimeout(timeout);
          clearTimeout(idle);
          transfer.abort();
          if (stream) stream.cancel().catch(()=>{});
          detach?.();
          if (audio) {
            audio.onended=audio.onerror=audio.onplaying=null;
            audio.pause();
            audio.removeAttribute('src');
            audio.load();
          }
          if (url) URL.revokeObjectURL(url);
          if (fileStop===interrupt) fileStop=null;
          resolve(ok);
        };
        const timedOut=()=>{stage(8);finish(false);};
        const timeout=setTimeout(timedOut,70000);
        const cancelFile=()=>finish(false);
        const interrupt=fileStop=()=>{stage(6);cancelFile();};
        function current() {
          if (finished) return false;
          if (!active()) interrupt();
          else if (!allowed()) { stage(7); cancelFile(); }
          return !finished;
        }
        function checkPrivacy() {
          if (!current()) return;
          privacy=setTimeout(checkPrivacy,100);
        }
        if (audio) {
          audio.onended=()=>finish(active() && complete && started);
          audio.onerror=cancelFile;
          audio.onplaying=()=>{
            if (!active()) return cancelFile();
            if (!started && timing) timing.play_ms=elapsed();
            started=true;
          };
        }
        async function load() {
          if (pcmAudio) {
            stage(2);
            const waking=speak.wake();
            if (waking) {
              idle=setTimeout(timedOut,3000);
              await waking;
              clearTimeout(idle);
            }
            if (!current()) return;
          }
          const res=await fetch('/internal/v1/appliance/living/realtime/turn',{
            method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},
            signal:transfer.signal,body:JSON.stringify({session_id:data.session_id,turn_token:data.turn_token,
              speech_for:id,text,...(streamAudio ? {stream_audio:true} : {})})
          });
          if (!current() || !res.ok) return cancelFile();
          if (audio) detach=speak.readFile(audio);
          if (!streamAudio || !res.headers || (res.headers.get('content-type')||'').split(';')[0]!=='application/x-ndjson') {
            if (!audio) return cancelFile();
            const result=await res.json();
            if (finished || !active() || result.turn_id!==id || typeof result.wav!=='string' || !result.wav.startsWith('UklG') ||
                result.wav.length>4300000) return cancelFile();
            complete=true;
            audio.src='data:audio/wav;base64,'+result.wav;
            return audio.play();
          }
          idle=setTimeout(timedOut,12000);
          stream=res.body.getReader();
          const decoder=new TextDecoder();
          let media, buffer, pcm;
          if (pcmAudio) {
            stage(2);
            pcm=speak.readPcm(res.headers.get('X-Eva-Buffered-Audio')==='1');
            if (!pcm) return cancelFile();
            detach=()=>pcm.disconnect();
            stage(3);
            checkPrivacy();
          } else {
            media=new MediaSource();
            const opened=new Promise(resolve=>media.addEventListener('sourceopen',resolve,{once:true}));
            audio.preload='auto';
            audio.src=url=URL.createObjectURL(media);
            audio.play().catch(cancelFile);
            await opened;
            if (finished || !active()) return cancelFile();
            buffer=media.addSourceBuffer('audio/mpeg');
            buffer.onerror=cancelFile;
          }
          let rest='', size=0, count=0;
          const frameMs=res.headers.get('X-Eva-PCM-Frame-Ms')==='40' ? 40 : 80;
          let opening=pcm ? [] : null;
          const onPlayed=()=>{
            if (!finished && active() && timing) timing.play_ms=elapsed();
          };
          function startPcm(done) {
            if (!opening?.length) return;
            // Spend only the missing playout lead. A full batch in this
            // network read already covers the next packet's arrival.
            const readyMs=opening.reduce((n,bytes)=>n+bytes.length,0)/48;
            const lead=done ? 0 : (frameMs+5-Math.max(0,readyMs-frameMs))/1000;
            for (const bytes of opening) pcm.append(bytes,onPlayed,lead);
            opening=null;
          }
          while (current()) {
            const chunk=await stream.read();
            if (!current() || chunk.done || (size+=chunk.value.length)>(pcm ? 4100000 : 2300000)) return cancelFile();
            const lines=(rest+decoder.decode(chunk.value,{stream:true})).split('\n');
            rest=lines.pop();
            if (rest.length>131072) return cancelFile();
            for (const line of lines) {
              if (!current()) return;
              const part=JSON.parse(line);
              if (part.turn_id!==id) return cancelFile();
              if (part.done===true && count && !part.mp3 && !part.pcm24) {
                clearTimeout(idle);
                complete=true;
                stage(4);
                if (pcm) {
                  startPcm(true);
                  finish(await pcm.drain() && current());
                }
                else media.endOfStream();
                return;
              }
              const packet=pcm ? part.pcm24 : part.mp3;
              if (part.done || typeof packet!=='string' || !packet || packet.length>(pcm ? 5120 : 131072))
                return cancelFile();
              const bytes=Uint8Array.from(atob(packet),ch=>ch.charCodeAt(0));
              if (pcm) {
                if (opening) opening.push(bytes);
                else pcm.append(bytes,onPlayed);
                if (timing) {
                  if (!count) timing.queue_ms=elapsed();
                  timing.pcm_blocks=count+1;
                }
              } else {
                await new Promise(resolve=>{
                  buffer.onupdateend=resolve;
                  buffer.appendBuffer(bytes);
                });
              }
              clearTimeout(idle);
              idle=setTimeout(timedOut,8000);
              count++;
            }
            startPcm(false);
          }
        }
        load().catch(cancelFile);
      });
    }
    function nextTiming() {
      const {first_onset_ms,first_uplink_ms}=pc.evaTiming || {};
      return pc.evaTiming=first_onset_ms===undefined ? {} : {first_onset_ms,first_uplink_ms};
    }
    let busy=0, repeat;
    let taskCapture=data.task_audio===true;
    const taskWords = text => clean(text).toLowerCase().replace(/[.?!]+$/u,'').trim();
    // Rust supplies both hints. Only Core may select a source or a room.
    const readPattern = pattern => offload && pattern ? new RegExp('^(?:' + pattern + ')$', 'iu') : null;
    const taskStatus = readPattern(data.task_status_pattern);
    const roomRead = readPattern(data.room_read_pattern);
    function wantsCoreRead(words) {
      const text=taskWords(words);
      return taskStatus?.test(text) || roomRead?.test(text);
    }
    function sameTaskQuestion(task,words) {
      const final=taskWords(words);
      if (task.phrase===final) return true;
      // A room or quantity change is a new question. A task topic can
      // never establish equivalence for a measurement.
      if (task.room) return false;
      // Rust captures only the named topic, once per alternative. Compare
      // complete questions only within the same microphone turn.
      const topic=text=>taskStatus?.exec(text)?.slice(1).find(Boolean);
      const name=topic(task.phrase);
      return !!name && name===topic(final);
    }
    function conflictsWithTask(task) {
      const words=draft?.words;
      return meaningful(words) && !task.phrase.startsWith(taskWords(words)) &&
        !sameTaskQuestion(task,words);
    }
    function interruptTask(task) {
      playedRead=undefined;
      generation++;
      fileStop?.();
      task.resolve(false);
    }
    async function submit(id, transcript, script=false, task=null, playedTurn=null) {
      if (closed || !id || seen.has(id) || (!task && !clean(transcript))) {
        task?.resolve(false);
        return;
      }
      seen.add(id);
      playedRead=undefined;
      const gen = generation;
      const active = () => live(gen);
      // Only counters for the latest live response. Zero is receipt of
      // the final user transcript, NOT the acoustic end of speech.
      const start = Date.now(), elapsed = () => Math.max(0,Date.now()-start);
      const timing = script ? null : nextTiming();
      busy++;
      if (!script) event({type:'delegation.created'});
      let text='', played=false, approved=transcript, publicFact=false, guestReply=false, taskAudio=false, roomReading=false;
      try {
        if (script) text=clean(transcript);
        else {
          // A delayed Android upload must not race the request it authorizes.
          // Only the server can decide speaker identity. The monitor has a
          // bounded abort and a new turn invalidates the waiting submission.
          const probe=task?.probe || pc.evaProbe;
          if (offload && probe?.id===id && probe.check) {
            await probe.check;
            if (!active()) return;
          }
          if (task?.room && conflictsWithTask(task)) {
            // Still unclaimed. Only an identical final may use this probe.
            task.miss=true;
            return;
          }
          const visual=!task && offload && !window.evaWallPrivate && wantsDocument(transcript);
          const proof=pcmAudio && playedTurn && (playedTurn.room ? roomRead : taskStatus)?.test(taskWords(transcript));
          counts.submitted++;
          const res = await fetch('/internal/v1/appliance/living/realtime/turn', {
            method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json'},
            signal:stop.signal,body:JSON.stringify({session_id:data.session_id, turn_token:data.turn_token,
              ...(offload && probe?.id===id && probe.reason ? {speaker_check:probe.reason} : {}),
              ...(proof ? {played_turn_id:playedTurn.id} : {}),
              turn_id:id,...(task ? {task_audio:true} : {transcript}),...(visual ? {show_on_wall:true} : {}),...(streamAudio ? {stream_audio:true} : {})})
          });
          if (!res.ok || !active()) return;
          const result = await res.json();
          if (!active() || result.turn_id !== id) return;
          if (task && result.task_miss===true && result.text===null) {
            task.miss=true;
            return;
          }
          if (typeof result.text !== 'string') return;
          if (result.screen_text && (!visual || !showDocument(result.text,result.screen_text))) {
            onFailure?.('Het document kon niet worden getoond.'); return;
          }
          taskAudio=result.task_audio===true;
          roomReading=result.room_reading===true;
          publicFact=result.public_fact===true;
          guestReply=result.guest_reply===true;
          if (task?.room) {
            if (conflictsWithTask(task) || result.local_room!==true || taskAudio || publicFact || (guestReply && roomReading) ||
                (!guestReply && window.evaWallPrivate)) return;
          } else if (result.local_room===true || (task && !taskAudio)) return;
          approved=result.text;
          text=clean(approved);
          timing.core_ms=elapsed();
          if (text) counts.core_replies++;
          if (task) task.resolve(!!text);
        }
        if (!text) return;
        if (offload) speak(false);
        else speak?.reader?.(prepareOutput());
        if (!task && draft && (draft.id!==id || draft.text!==text)) dropDraft();
        event({type:'turn.created',turn:{role:'assistant',id:'core_'+id}});
        event({type:'output_transcript.added',turn_id:'core_'+id,delta:text});
        if (offload) {
          played=await playDisplay(id,approved,active,timing,elapsed,publicFact,guestReply);
          // A completed handoff is not a barge-in. A new answer ID can
          // open immediately, but the retired speaker IDs stay blocked.
          if (played && active() && !script) {
            interrupted=false;
            counts.played_replies++;
            // drain() has finished every PCM packet, including voiced input.
            if (pcmAudio && !guestReply && !publicFact &&
                ((roomReading && (!task || task.room)) || (taskAudio && data.task_playback_proof===true)))
              playedRead={id,room:roomReading};
            if (!task && taskAudio && pcmAudio && earlyWall && data.protocol==='codex_v3') {
              taskCapture=true;
              pc.evaTaskCapture?.(true);
            }
          }
          return;
        }
        let failedPreview=false;
        async function verified(part) {
          for (let attempt=0;attempt<(passive||failedPreview?1:2) && active();attempt++) {
            const renderer = await warm();
            if (!active()) return null;
            rendering=true;
            const buffer = await renderer?.render(part);
            if (!active()) return null;
            rendering=false;
            if (buffer) return buffer;
            if (!passive) { renderer?.close(); reader=null; }
          }
          return null;
        }
        // Only rendered sound is reusable, never a turn or its authority.
        // Match the exact script AFTER Core has authorized this new turn.
        const key = !script && text.length<=240 ? await audioKey(text) : null;
        if (!active()) return;
        let replay = key && clip?.key===key && Date.now()<clip.until ? clip.buffer : null;
        const clipHit=!!replay;
        if (!replay && draft?.audio && draft.id===id && draft.text===text) {
          const prepared=await draft.audio;
          if (!active()) return;
          if (prepared) {
            replay=prepared;
            draft=null;
          } else { failedPreview=true; dropDraft(); }
        }
        clearClip();
        const pair=script||replay||window.EvaDisplayNative||data.protocol!=='codex_v3' ? null : concurrentParts(text);
        const parts=pair || (script||replay ? [text] : speechGroups(text));
        let next, deadline;
        if (pair) {
          extra=new AbortController();
          const own=extra;
          const stopped=new Promise(resolve=>own.signal.addEventListener('abort',()=>resolve(null),{once:true}));
          const prepare=openReader(data,ctx,own.signal,null,true).then(async r=>{
            try { return active() ? await r.render(pair[1]) : null; }
            finally { r.close(); }
          }).catch(()=>null);
          next=Promise.race([prepare,stopped]);
          // A slow secondary connection must never block the primary
          // beyond the first sentence plus a short natural pause.
          deadline=()=>own.abort();
        }
        let playback=Promise.resolve(), reusable;
        for (const [index,part] of parts.entries()) {
          let early;
          if (index===1 && next) {
            const timeout=setTimeout(deadline,Math.min(65000,Math.ceil(playing?.buffer.duration*1000||0)+850));
            try { early=await next; } finally { clearTimeout(timeout); }
          }
          if (!active()) return;
          const buffer = replay || early || await verified(part);
          await playback;
          if (!buffer || !active()) return;
          await ctx.resume();
          if (!active()) return;
          const source=ctx.createBufferSource();
          playing=source;
          source.buffer=buffer;
          if (parts.length===1 && key && !clipHit && buffer.duration<=10) reusable=buffer;
          source.connect(output);
          playback = new Promise(resolve => {
            source.onended=()=>{ source.disconnect(); if (playing===source) playing=null; resolve(); };
            source.start();
          });
          if (timing && timing.play_ms === undefined) timing.play_ms=elapsed();
        }
        await playback;
        played=active();
        if (played && !script) counts.played_replies++;
        if (played && reusable) {
          clip={key,buffer:reusable,until:Date.now()+45000};
          timer=setTimeout(clearClip,45000);
        }
      } catch (_) { /* A transport failure never repeats an action. */ }
      finally {
        busy--;
        task?.resolve(false);
        if (active() && (!task || text)) {
          if (!task) dropDraft();
          extra?.abort(); extra=null;
          event({type:'turn.done',turn:{role:'assistant',id:'core_'+id,transcript:text}});
          if (!played) onFailure?.(text ? 'Het antwoord staat op het scherm.' : 'Geen antwoord ontvangen van Eva.');
        }
      }
    }
    let typed=0, started=false, candidate=null, acknowledged='';
    // V3 timestamps are on one media clock. Its first output word can
    // precede the assistant turn ID by several hundred milliseconds.
    let leadWord, mirrored, inputEnd=-1, outputEnd=-1;
    function timedWord(m,kind) {
      if (!offload || data.protocol!=='codex_v3' || m.item?.type!==kind ||
          !m.item.id || typeof m.item.text!=='string' || !meaningful(m.item.text) ||
          !Number.isSafeInteger(m.start_ms) || !Number.isSafeInteger(m.end_ms) ||
          m.start_ms<0 || m.end_ms<=m.start_ms || m.start_ms<(kind==='input_transcript'?inputEnd:outputEnd)) return false;
      if (kind==='input_transcript') inputEnd=m.end_ms;
      else outputEnd=m.end_ms;
      return true;
    }
    const earlyWall=streamAudio && data.stream_preview;
    // The local stage may announce an existing result through the checked
    // reader. An incoming provider event can never request a reading.
    dc.evaRead = words => {
      if (draft?.early) dropDraft();
      if (busy || rendering || playing || closed || inputId || draft || question) return;
      return submit('script_'+(++typed),words,true);
    };
    if (passive) {
      warm().then(r=>{
        if (!r || closed) return;
        sink.call(pc,{streams:[output.stream],track:output.stream.getAudioTracks()[0]});
        event({type:'session.started'});
      });
      return;
    }
    // A direct chat needs a single connection until a request needs Core.
    if (!direct) warm();
    dc.evaInitial = words => submit('opening',words);
    dc.evaTyped = words => { cancel(); return submit('typed_'+(++typed),words); };
    // The local buffer can fill before Realtime emits even the first word.
    // No UI event, speaker change, transcript submission or audible output.
    let hints=0;
    function localDraft() {
      if (!draft) {
        const d=draft={id:'local_'+(++hints),early:true,words:'',count:0,abort:new AbortController()};
        d.hintTimer=setTimeout(()=>{if (draft===d && d.early) dropDraft();},6500);
      }
      return draft;
    }
    function previewTask(d) {
      const frame=pcmSource?.();
      if (!frame || frame.samples>64000 || frame.samples<5120) return;
      const task=d.task ||= {id:'local_'+(++hints),offset:0,count:0,chain:Promise.resolve(),captureId:frame.captureId};
      if (frame.captureId!==task.captureId) { task.failed=true; return; }
      if (task.final || task.failed || (task.pending?.samples ?? task.offset)>=frame.samples) return;
      // One in flight, one cumulative snapshot waiting. Reserve the last
      // request for the final suffix even under repeated short pauses.
      if (task.count>=15 && !frame.quiet) return;
      task.final=!!frame.quiet;
      if (task.pending) { task.pending=frame; return; }
      task.pending=frame;
      task.chain=task.chain.then(async()=>{
        if (closed || d!==draft || task.failed) return;
        const frame=task.pending, offset=task.offset, final=!!frame.quiet;
        task.pending=null;
        task.offset=frame.samples;
        task.count++;
        const pcm=frame.from ? frame.from(offset) : btoa(atob(frame.pcm).slice(offset*2));
        const res=await fetch('/internal/v1/appliance/living/realtime/prepare-audio',{
          method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json'},
          signal:d.abort.signal, body:JSON.stringify({session_id:data.session_id, turn_token:data.turn_token,
            turn_id:task.id, offset, pcm, final, task_audio:true, local_rooms:true})
        });
        if (!res.ok) { task.failed=true; return; }
        if (!final) return;
        const result=await res.json();
        if (d!==draft || closed || result.turn_id!==task.id || result.matched!==true) return;
        task.room=result.read_kind==='room';
        task.phrase=taskWords(result.utterance || '');
        if (!task.phrase) return;
        // A matched opening is still only a hint until both peers are ready.
        task.match=frame;
        resumeTask();
      }).catch(()=>{task.failed=true;});
    }
    function resumeTask() {
      const task=draft?.task;
      if (!started || dc.readyState!=='open' || !task?.match || closed || window.evaWallPrivate ||
          task.failed || question?.output || question?.visual || busy || playing || rendering) return;
      const frame=task.match;
      task.match=null;
      // Fragments cannot authorize a reading. They can veto a conflicting
      // local result before it claims this speaker's sample.
      if (inputId && conflictsWithTask(task)) return;
      const current=pcmSource?.();
      if (!current?.quiet || current.captureId!==task.captureId || current.voiceEnd!==frame.voiceEnd || current.samples<frame.samples ||
          !atob(current.pcm).startsWith(atob(frame.pcm))) return;
      const probe=pc.evaTaskSpeaker?.(task.id);
      if (!probe?.check || probe.reason!=='submitted') return;
      task.probe=probe;
      task.providerId=inputId;
      repeat=task;
      task.accepted=new Promise(resolve=>{task.resolve=resolve;});
      speak(false);
      submit(task.id,'',false,task);
    }
    if (pcmAudio && earlyWall && data.protocol==='codex_v3') {
      let opening=false;
      pc.evaPrepareOpening=(input,mon)=>{
        if (!input || !mon || !taskCapture || started || closed || opening || window.evaWallPrivate) return;
        mon.taskCapture(true);
        // Replay the retained opening as one batch. Only its last snapshot
        // is sent, including the full quiet tail if already present.
        input.observe(mon);
        opening=true;
        pc.evaPreviewReady();
      };
      dc.addEventListener('open',resumeTask,{once:true});
      pc.evaPreviewReady=()=>{
        if (closed || !(started || opening) || busy || playing || rendering) return;
        const d=localDraft();
        if (taskCapture && !window.evaWallPrivate && !question?.output && !question?.visual) previewTask(d);
        // The admitted task packet already prepares this reader on the server.
        // Keep the separate warmup for calls without a usable local preview.
        if (!started || d.warmed || (d.task && !d.task.failed)) return;
        d.warmed=true;
        // No samples or words cross this boundary. The reader waits locally
        // for the handoff, even on a false start or a direct model reply.
        fetch('/internal/v1/appliance/living/realtime/prepare',{
          method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json'},
          signal:d.abort.signal, body:JSON.stringify({session_id:data.session_id,
            turn_token:data.turn_token, turn_id:d.id, stream_audio:true, warm_reader:true})
        }).catch(()=>{});
      };
    } else if (data.prepare_audio && data.prepare_voice && data.protocol==='codex_v3' && pcmSource) {
      pc.evaPreviewReady=()=>{
        if (closed || !started || busy || playing || rendering) return;
        if (inputId) {
          const pending=draft;
          if (pending) Promise.resolve().then(()=>audioHint(pending));
          return;
        }
        if (draft && !draft.early) return;
        const d=localDraft();
        Promise.resolve().then(()=>audioHint(d));
      };
    }
    const meaningful = words => /[\p{L}\p{N}]/u.test(clean(words).replace(/\[[^\]]*(?:\]|$)|\([^)]*(?:\)|$)|<[^>]*(?:>|$)/g,''));
    dc.onmessage = message => {
      if (closed) return;
      let m;
      try { m=directEvent(data,dc,JSON.parse(message.data)); } catch (_) { return; }
      if (m.type==='error' || m.type==='session.closed') {
        // A terminal session can precede transport closure. Stop the independent
        // HTTP reader immediately and let the wall's channel close handler rearm.
        if (offload && m.type==='session.closed') { dispose(); dc.close(); }
        else silence();
        return event(m);
      }
      if (m.type==='session.started') {
        if (started) return;
        started=true;
        if (taskCapture) pc.evaTaskCapture?.(true);
        ctx?.resume().catch(()=>{});
        if (!nativeDialogue) sink.call(pc,{streams:[output.stream],track:output.stream.getAudioTracks()[0]});
        event(m);
        resumeTask();
        return;
      }
      if (m.type==='delegation.created') {
        // V3 can withhold turn.done until its client acknowledges the
        // handoff. Never run the proposed action or forward its rewritten
        // text. A fixed punctuation mark on the muted input peer releases
        // the final transcript. Only that transcript may enter Core.
        const item=m.item;
        // A noise-only start must not hide a preceding completed question.
        const pendingId=direct && question && item?.user_bidi_turn_id===question.id
          ? question.id : candidate?.start.turn.id || inputId || question?.id;
        if (data.protocol!=='codex_v3' || !pendingId || pendingId===acknowledged ||
            item?.type!=='delegation' || item.target!=='client' ||
            item.user_bidi_turn_id!==pendingId || !item.handoff_id || dc.readyState!=='open') return;
        acknowledged=pendingId;
        if (direct) {
          counts.handoffs++;
          // An acknowledged handoff can precede even the first word.
          // A bare VAD start without a handoff still does nothing.
          if (!question && !busy && candidate?.start.turn.id===pendingId) confirm();
          if (question?.id===pendingId) {
            holdSpeaker(pendingId);
            waitForFinal(question);
          }
          speak(false);
          if (!offload) warm();
        }
        if (draft?.id===pendingId) {
          if (earlyWall) anticipate(pendingId,'');
          else draft.begin?.();
        }
        dc.send(JSON.stringify({type:'session.context.append',channel:'speakable',
          content:[{type:'input_text',text:'.'}]}));
        if (direct && question?.id===pendingId) handoff(question);
        return;
      }
      if (direct && (m.turn?.role==='assistant' || m.type==='output_transcript.added')) {
        const q=question;
        const rid=m.turn?.id || m.turn_id || m.item?.turn_id;
        if (q?.coreRead) {
          // A muted provider answer marks the same speech boundary as a
          // direct answer. Verify in parallel, never submit draft words.
          if (m.type==='turn.created' && rid && !pastAnswers.has(rid) && !q.earlyAnswer &&
              !candidate && !busy && !interrupted && !fileStop && q.id===inputId &&
              q.id!==acknowledged && repeat?.providerId!==inputId) {
            q.earlyAnswer=rid;
            holdSpeaker(q.id);
          }
          if (rid && m.turn?.role==='assistant') pastAnswers.add(rid);
          return;
        }
        if (repeat && repeat.providerId===q?.id) return;
        // Open only the existing remote track for a current, uninterrupted
        // spoken turn. A fragment cannot submit a request or set the caption.
        if (m.type==='output_transcript.added' && timedWord(m,'output_transcript') &&
            q && !q.answer && !q.earlyAnswer && !q.output && !q.visual && !rid &&
            !candidate && !busy && !interrupted && !fileStop && q.id!==acknowledged &&
            q.inputEnd>0 && (m.start_ms>=q.inputEnd ||
              (m.start_ms===q.inputStart && m.end_ms===q.inputEnd)) && m.start_ms<=q.inputEnd+1600 &&
            !wantsDocument(q.words || draft?.words || '')) {
          observeOutput(q);
          pc.evaHoldSpeaker?.(q.id);
          speak(true);
        }
        // V3 sometimes reports the first assistant words and turn before
        // finalizing the user's words. Keep them on that question only.
        if (q && !q.words && q.id!==acknowledged && !candidate &&
            !(rid && pastAnswers.has(rid)) && q.id===inputId) {
          const pending=q.pending ||= [];
          // Older peers may send the assistant ID first.
          if (offload && !interrupted && !fileStop && !q.visual && repeat?.providerId!==inputId &&
              m.type==='turn.created' && rid && !q.earlyAnswer) {
            q.earlyAnswer=rid;
            pc.evaHoldSpeaker?.(q.id);
            speak(true);
          }
          if (pending.length<64) pending.push(m);
          return;
        }
        if (!q?.words || q.id===acknowledged || (rid && pastAnswers.has(rid))) {
          if (rid && m.turn?.role==='assistant') pastAnswers.add(rid);
          return;
        }
        if (m.type==='turn.created' && m.turn.id && !q.answer) {
          q.answer=m.turn.id;
          // An announcement is not an answer. Keep the existing handoff
          // timer until this turn produces actual attributed content.
          if (!fileStop) speak(true);
          return event(m);
        }
        if (!q.answer || (rid && rid!==q.answer)) return;
        if (m.type==='output_transcript.added') {
          const piece=m.item?.text || m.delta || m.transcript || m.text;
          if (clean(piece)) observeOutput(q);
          if (!offload) return event(m);
          // V3 can emit unlabelled fragments from an abandoned response.
          // Only the matching final transcript owns the display. Retain
          // explicitly attributed chunks as a fallback for an empty final.
          if (rid===q.answer && typeof piece==='string')
            q.caption=((q.caption || '')+piece).slice(0,12000);
          return;
        }
        if (m.type==='turn.done' && m.turn.id===q.answer) {
          pastAnswers.add(q.answer);
          clearTimeout(q.timer);
          if (!clean(m.turn.transcript) && !q.output) {
            handoff(q);
            return;
          }
          if (offload) {
            const caption=clean(m.turn.transcript) || clean(q.caption);
            if (caption) event({type:'output_transcript.added',turn_id:q.answer,delta:caption});
          }
          seen.add(q.id);
          dropDraft();
          question=null;
          // Audio may trail the data channel. Never reopen on old events.
          interrupted=false;
          tailTimer=setTimeout(()=>speak(false),400);
          return event(m);
        }
        return;
      }
      if (offload && m.type==='input_audio_buffer.speech_stopped' && inputId &&
          (m.item_id || m.turn_id)===inputId) {
        holdSpeaker(inputId);
        return;
      }
      if (m.type==='input_transcript.added') {
        const fragmentId=m.turn_id || m.item?.turn_id;
        if (fragmentId && (candidate || inputId) && fragmentId!==(candidate?.start.turn.id || inputId)) return;
        const stamped=timedWord(m,'input_transcript') && inputEnd>outputEnd;
        const fragment=m.item?.text || m.transcript || m.delta || m.text || '';
        if (earlyWall && typeof fragment==='string' && !candidate && !inputId && meaningful(fragment)) {
          leadWord={id:m.turn_id || m.item?.turn_id, text:fragment.slice(0,240), start:m.start_ms, end:stamped ? inputEnd : 0, time:Date.now()};
          return;
        }
        if (earlyWall && (candidate || inputId)) mirrored={id:candidate?.start.turn.id || inputId, fragment};
        if (candidate) {
          candidate.words+=fragment;
          if (meaningful(candidate.words)) confirm();
        } else if (inputId && streamAudio && data.stream_preview) {
          anticipate(inputId, m.item?.text || m.transcript || m.delta || m.text || '');
        }
        if (inputId && !candidate && repeat?.providerId!==inputId) {
          if (stamped && question?.id===inputId) Object.assign(question,{inputStart:m.start_ms,inputEnd});
          waitForFinal(question);
          event(m);
        }
        return;
      }
      if (m.type==='turn.delta' && candidate && m.turn_id===candidate.start.turn.id && typeof m.delta==='string') {
        candidate.words+=m.delta;
        if (meaningful(candidate.words)) {
          const words=candidate.words;
          confirm();
          if (earlyWall && repeat?.providerId!==m.turn_id) event({type:'input_transcript.added',turn_id:m.turn_id,item:{text:words}});
        }
        return;
      }
      if (m.type==='turn.delta' && m.turn_id===inputId) {
        waitForFinal(question);
        const duplicate=earlyWall && mirrored?.id===m.turn_id && mirrored.fragment===m.delta;
        mirrored=null;
        if (!duplicate) {
          anticipate(m.turn_id,m.delta);
          if (earlyWall && typeof m.delta==='string' && repeat?.providerId!==m.turn_id)
            event({type:'input_transcript.added',turn_id:m.turn_id,item:{text:m.delta}});
        }
        return;
      }
      if (m.turn?.role!=='user' || !m.turn.id || seen.has(m.turn.id)) return;
      if (m.type==='turn.created') {
        if (direct && (question?.id===m.turn.id || inputId===m.turn.id)) return;
        const lead=leadWord;
        leadWord=mirrored=null;
        // A noise marker can overtake the final transcript of a short
        // question. Keep only the displaced empty start for this live turn.
        if (offload && candidate && candidate.start.turn.id!==m.turn.id && !candidate.words) {
          displacedStart={id:candidate.start.turn.id, until:Date.now()+8000};
        }
        candidate={start:m,words:m.turn.transcript || ''};
        if (earlyWall && lead && !candidate.words && (!lead.id || lead.id===m.turn.id) &&
            Date.now()-lead.time<150) {
          candidate.words=lead.text;
          mirrored={id:m.turn.id,fragment:lead.text};
          confirm();
          if (question?.id===m.turn.id) Object.assign(question,{inputStart:lead.start,inputEnd:lead.end});
          if (repeat?.providerId!==m.turn.id) event({type:'input_transcript.added',item:{text:lead.text}});
        } else if (meaningful(candidate.words)) confirm();
        return;
      }
      if (m.type!=='turn.done') return;
      const words=clean(m.turn.transcript);
      if (displacedStart?.id===m.turn.id) {
        const fresh=Date.now()<displacedStart.until;
        displacedStart=null;
        if (!fresh || !meaningful(words)) return;
        const newer=candidate;
        candidate={start:{type:'turn.created',withoutSample:true,turn:{role:'user',id:m.turn.id}},words};
        confirm();
        candidate=newer;
      } else if (candidate?.start.turn.id===m.turn.id) {
        if (!meaningful(words)) { candidate=null; return; }
        confirm();
      }
      if (m.turn.id!==inputId) return;
      // A placeholder final can precede the populated final on the same
      // delegated turn. Never use fragments or act after its original deadline.
      if (offload && !words && question?.id===acknowledged && question?.timer) {
        const q=question;
        q.empty ??= setTimeout(()=>incomplete(q),650);
        return;
      }
      clearTimeout(question?.empty);
      inputId='';
      if (!meaningful(words)) {
        if (direct) incomplete(question);
        else silence();
        dropDraft();
        return;
      }
      if (draft) {
        clearTimeout(draft.hintTimer);
        clearTimeout(draft.batch);
        draft.abort.abort();
        draft.pending?.abort();
        draft.words='';
        draft.begin=null;
      }
      if (repeat?.providerId===m.turn.id) {
        const task=repeat;
        const q=question;
        clearTimeout(q?.timer);
        const corrected=!sameTaskQuestion(task,words);
        if (corrected) interruptTask(task);
        task.accepted.then(ok=>{
          if (closed || task!==repeat || q!==question) return;
          repeat=null;
          if (ok && !corrected) {
            seen.add(m.turn.id);
            silence();
            dropDraft();
            return;
          }
          if (task.miss && !corrected) {
            // The read-only lookup left the sample unclaimed. The same final
            // question can now use its original ID, once, on the ordinary path.
            seen.add(m.turn.id);
            seen.delete(task.id);
            silence();
            dropDraft();
            pc.evaProbe=task.probe;
            submit(task.id,words);
            return;
          }
          // A correction must take the ordinary path, never inherit the
          // sample or the already accepted playback of the local request.
          pc.evaProbe={id:m.turn.id,reason:'displaced'};
          event(m);
          if (q) { q.playedRead=undefined; q.words=words; handoff(q); }
        });
        return;
      }
      event(m);
      if (direct) {
        const q=question;
        if (!q || q.id!==m.turn.id || q.words) return;
        clearTimeout(q.timer);
        q.words=words;
        if (acknowledged===q.id || q.coreRead || wantsCoreRead(words) || (offload && wantsDocument(words))) handoff(q);
        else {
          if (q.output) observeOutput(q);
          else q.timer=setTimeout(()=>handoff(q),4500);
          const pending=q.pending || [];
          q.pending=null;
          const created=pending.find(e=>e.type==='turn.created');
          if (created) {
            for (const e of [created,...pending.filter(v=>v!==created)]) {
              if (question!==q) break;
              dc.onmessage({data:JSON.stringify(e)});
            }
          }
        }
        return;
      }
      submit(m.turn.id,words);
    };
    function confirm() {
      if (!candidate) return;
      displacedStart=null;
      // The late provider copy of a local task is still the same turn.
      const previous=repeat && playedRead?.id===repeat.id ? undefined : playedRead;
      if (previous) playedRead=undefined;
      if (draft?.early) {
        clearTimeout(draft.hintTimer);
        if (repeat && !repeat.providerId) repeat.providerId=candidate.start.turn.id;
        draft.early=false;
        draft.id=candidate.start.turn.id;
      } else cancel();
      window.evaCloseDocument?.();
      inputId=candidate.start.turn.id;
      if (direct) {
        question={id:inputId,visual:offload && wantsDocument(candidate.words),playedRead:previous};
        if (pcmAudio) {
          nextTiming();
          speak.wake?.()?.catch(()=>{});
        }
        waitForFinal(question);
        // For a fresh exchange RTP can lead the first transcript event.
        // On interruption wait for a new answer ID before reopening.
        if (repeat?.providerId!==inputId) speak(!offload && !interrupted && inputId!==acknowledged);
      }
      if (!repeat || repeat.providerId!==inputId) event(candidate.start);
      anticipate(inputId,candidate.words);
      if (draft && data.prepare_audio && pcmSource) {
        const d=draft;
        audioHint(d);
        d.hintTimer=setTimeout(()=>audioHint(d),540);
      }
      candidate=null;
    }
  };
})();

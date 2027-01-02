(function(){
  const $=id=>document.getElementById(id);
  const title=spec=>spec.model_id.startsWith('gemini') ? 'Gemini Live 1' :
    spec.model_id.endsWith('-mini') ? 'ChatGPT Realtime Mini' : 'ChatGPT Realtime';
  window.evaVoiceChoice=rt=>({
    model:rt?.selected_model || rt?.model || 'gpt-realtime-2.1',
    voice:rt?.selected_voice || rt?.voice || '',
    gemini:(rt?.selected_model || rt?.model || '').startsWith('gemini')
  });
  // The worker and Dutch recognizer stay warm for 15 minutes. Speaker models retire after 60s.
  // A real native tap or wake may prepare it again. No periodic refresh.
  let pending=false, nextStandby=0, nextRecognition=0;
  window.evaWallStandby=(rt,activating=false)=>{
    const now=Date.now();
    const due=activating && window.evaNativeMic ? nextRecognition : nextStandby;
    if (typeof document==='undefined' || document.visibilityState!=='visible' || !rt || rt.ready===false ||
        typeof RTCPeerConnection!=='function' || !(window.evaNativeMic || window.navigator?.mediaDevices?.getUserMedia) ||
        !/^gpt-realtime-2\.1(?:-mini)?$/.test(rt.selected_model || rt.model) || pending || now<due) return;
    pending=true;
    fetch('/internal/v1/appliance/living/realtime/standby',{
      method:'POST', credentials:'same-origin', signal:window.AbortSignal?.timeout?.(10000)
    }).then(async r=>r.ok && (await r.json()).ok===true)
      .catch(()=>false).then(ready=>{
        if (ready) {
          nextStandby=now+14*60000;
          nextRecognition=now+55000;
        } else nextStandby=nextRecognition=Date.now()+10000;
        pending=false;
      });
  };
  // Only the first authorized snapshot may warm a native screen on load.
  // This never arms a disabled microphone or runs on periodic updates.
  window.evaWallBoot=rt=>{
    if (window.evaNativeMic && rt?.ready) window.evaWallStandby(rt);
  };
  window.evaBindWallTalk=({idle,toggle})=>{
    const button=$('eva-orb-btn');
    button.addEventListener('pointerdown',event=>{
      if (event.isPrimary && event.button===0) window.evaWallStandby(idle(),true);
    });
    document.addEventListener('visibilitychange',()=>{
      if (button.classList.contains('listening')) window.evaWallStandby(idle());
    });
    button.onclick=toggle;
    // Chromium initializes its audio codecs synchronously on the first peer.
    // Do it once on an idle native wall. No offer, device access or network.
    if (window.evaNativeMic && window.requestIdleCallback && window.RTCRtpSender?.getCapabilities) {
      window.setTimeout(()=>window.requestIdleCallback(()=>{
        const rt=idle();
        if (!rt || rt.ready===false || !window.evaNativeMic || document.visibilityState!=='visible' ||
            !/^gpt-realtime-2\.1(?:-mini)?$/.test(rt.selected_model || rt.model) ||
            window.navigator?.scheduling?.isInputPending?.()) return;
        try { window.RTCRtpSender.getCapabilities('audio'); } catch (_) {}
      }),8000);
    }
  };
  window.evaBindWallStage=(embedded,session,bridge)=>{
    const button=$('btn-open-3d-stage'), overlay=$('stage-live-overlay');
    if (embedded) button.style.display='none';
    button.onclick=event=>{
      if (!session() && !window.EvaDisplayNative && !/EvaUnifiDisplay/i.test(navigator.userAgent || '')) return;
      event.preventDefault();
      const frame=$('stage-live-iframe');
      if (frame && !frame.src) {
        frame.onload=()=>bridge()?.pushState();
        frame.src='/?kiosk=1&stage=1&embedded=1';
      }
      if (overlay) overlay.style.display='flex';
      bridge()?.pushState();
    };
    $('stage-live-back').onclick=()=>{ if (overlay) overlay.style.display='none'; };
  };
  window.evaWallInputState=(rt,active)=>{
    $('eva-orb-btn').classList.toggle('listening',active);
    $('wake-toggle-btn').classList.toggle('on',active);
    if (active) window.evaWallStandby(rt);
  };
  // A cold tap has no wake pre-roll. Start the existing capture immediately,
  // then move to the audio thread only during overlapping startup silence.
  // Never splice into a word, delay the microphone or feed both paths.
  window.evaColdTapCapture = (ctx, src, muted, legacy, receive) => {
    let node, closed=false, active=false, quiet=0, callbacks=0;
    function detach() {
      if (!node) return;
      node.port.onmessage=node.onprocessorerror=null;
      try { src.disconnect(node); } catch {}
      try { node.disconnect(); } catch {}
      node=null;
    }
    function stop() {
      if (closed) return;
      closed=true;
      if (!active) legacy.onaudioprocess=original;
      detach();
    }
    const original=legacy.onaudioprocess;
    legacy.onaudioprocess=event=>{
      if (active || closed) return;
      if (quiet) callbacks++;
      if (event.inputBuffer.getChannelData(0).some(x=>Math.abs(x)>.001)) {
        stop();
      }
      original(event);
    };
    void (async()=>{
      await ctx.audioWorklet.addModule('/internal/v1/appliance/static/vad-worklet.js');
      if (closed || ctx.currentTime > .18) return stop();
      node=new AudioWorkletNode(ctx,'eva-vad-worklet');
      node.onprocessorerror=()=>{
        if (closed) return;
        stop();
        if (active) {
          legacy.onaudioprocess=original;
          legacy.connect(muted);
          src.connect(legacy);
        }
      };
      node.port.onmessage=({data:{pcm16,rms}})=>{
        if (closed) return;
        if (!active) {
          if (pcm16.some(x=>Math.abs(x)>32) || ctx.currentTime > .28) { stop(); return; }
          // Silent 20 ms frames overlap two 1024-sample callbacks.
          if (++quiet < Math.ceil(2048 / (ctx.sampleRate * .02)) || callbacks < 2) return;
          active=true;
          legacy.onaudioprocess=null;
          legacy.disconnect();
          src.disconnect(legacy);
        }
        receive(pcm16,rms);
      };
      node.connect(muted);
      src.connect(node);
    })().catch(stop);
    return stop;
  };
  let shown='';
  window.evaWallVoiceSettings=(snapshot,active,force=false)=>{
    const rt=snapshot?.realtime_voice;
    if (!rt) return;
    const configured=window.evaVoiceChoice(rt);
    const current=active?.choice || configured;
    const badge=$('wall-engine');
    if (badge) {
      badge.textContent=(current.gemini?'Gemini':current.model.endsWith('-mini')?'ChatGPT Mini':'ChatGPT')+' ▾';
      badge.title='Spraakmodel · '+current.voice;
      badge.dataset.engine=current.gemini?'gemini':'chatgpt';
    }
    const key=configured.model+'/'+configured.voice;
    if (!force && key===shown) return;
    shown=key;
    const model=$('wall-model-sel'), voice=$('wall-voice-sel'), msg=$('wall-voice-msg');
    if (!model || !voice) return;
    const options=rt.models || [];
    model.replaceChildren(...options.map(spec=>new Option(title(spec),spec.model_id,false,spec.model_id===configured.model)));
    const fill=()=>{
      const spec=options.find(x=>x.model_id===model.value);
      const selected=spec && spec.model_id!==configured.model ? spec.default_voice : configured.voice;
      voice.replaceChildren(...(spec?.voices || rt.voices || []).map(v=>new Option(v,v,false,v===selected)));
    };
    fill();
    model.onchange=()=>{fill();msg.textContent='Tik op Bewaar om dit op alle schermen te gebruiken.';};
    if ($('wall-lang-sel') && snapshot.language) $('wall-lang-sel').value=snapshot.language;
    msg.textContent=active?'De keuze geldt vanaf het volgende gesprek.':'';
  };
  window.evaVoiceHeaders=()=>{
    const badge=$('wall-engine');
    return badge?.offsetWidth && badge.dataset.engine ? {'X-Eva-Wall-Voice':badge.dataset.engine}:{};
  };
  // Audio always travels on the peer's single RTP track. Gemini can open its
  // own "events" channel for replies, separate from the negotiated local one.
  window.evaGeminiChannel=(pc,ctx)=>{
    if (!window.isSecureContext) throw Error('Open Eva via HTTPS om te praten.');
    const local=pc.createDataChannel('events');
    const dc=Object.assign(new EventTarget(),{readyState:'connecting',send(){},close});
    const stats=pc.evaLiveStats={live_inputs:0,live_starts:0,live_finishes:0,live_resets:0};
    pc.geminiContext=ctx;
    let remote, user, reply, latest;
    const calls=new Set();
    function close(){
      if (dc.readyState==='closed') return;
      dc.readyState='closed';
      remote?.close();
      local.close();
      dc.dispatchEvent(new Event('close'));
      dc.onclose?.();
    }
    function emit(type,payload={}){
      dc.onmessage?.({data:JSON.stringify({type,...payload})});
    }
    function delegate(){
      if (user) { user.pending=true; return; }
      if (!latest || latest.delegated) return;
      latest.delegated=true;
      reply=null;
      pc.delegateLiveTurn?.(latest.id);
    }
    function receive({data}){
      if (dc.readyState==='closed') return;
      let m;
      try { m=JSON.parse(typeof data==='string'?data:new TextDecoder().decode(data)); }
      catch (_) { return close(); }
      const id=m.transcript_id;
      switch(m.event_type){
        case 'interaction.connected':
          if (dc.readyState==='open') return;
          dc.readyState='open';
          dc.onopen?.();
          emit('session.started');
          break;
        case 'output.interrupted':
          // The next user transcript can start BEFORE this event.
          stats.live_resets++;
          reply=latest=null;
          pc.resetLiveTurn?.();
          break;
        case 'output.transcript.start':
          if (m.source==='user') {
            pc.interruptReader?.();
            user={id,text:''};
            latest=null;
          } else if (m.source==='model' && latest && !latest.delegated && !reply) {
            stats.live_starts++;
            reply={id,text:''};
            emit('turn.created',{turn:{role:'assistant',id}});
          }
          break;
        case 'output.transcript.delta':
          if (m.transcription_type!=='final' || !m.text) return;
          if (user && id===user.id) user.text+=m.text;
          if (reply && id===reply.id) {
            reply.text+=m.text;
            emit('output_transcript.added',{turn_id:id,delta:m.text});
          }
          break;
        case 'output.transcript.stop':
          if (user && id===user.id) {
            const transcript=user.text.trim(), pending=user.pending;
            user=null;
            if (!transcript) return;
            stats.live_inputs++;
            latest={id};
            emit('turn.created',{turn:{role:'user',id,transcript}});
            emit('input_audio_buffer.speech_stopped',{item_id:id});
            emit('turn.done',{turn:{role:'user',id,transcript}});
            if (pending) delegate();
          } else if (reply && id===reply.id) {
            stats.live_finishes++;
            emit('turn.done',{turn:{role:'assistant',id,transcript:reply.text}});
            reply=latest=null;
          }
          break;
        case 'function_call':
          if (m.name!=='eva_core' || !m.call_id || calls.has(m.call_id)) return;
          calls.add(m.call_id);
          // No model-supplied arguments, household information or tool results cross this boundary.
          delegate();
          const channel=remote?.readyState==='open'?remote:local;
          channel.send(JSON.stringify({event_type:'function_result',name:'eva_core',call_id:m.call_id,
            is_error:false,result:{instruction:'Blijf stil. Eva verzorgt het antwoord.'}}));
          break;
        case 'interaction.status_update':
          if (m.status==='idle' && !user && !reply) delegate();
          break;
        case 'error': case 'interaction.completed': case 'interaction.failed': close();
      }
    }
    function listen(channel){
      channel.binaryType='arraybuffer';
      channel.onmessage=receive;
      channel.onclose=channel.onerror=close;
    }
    listen(local);
    pc.ondatachannel=({channel})=>{
      if (channel.label!=='events' || remote || dc.readyState==='closed') return channel.close();
      listen(remote=channel);
    };
    return dc;
  };
})();

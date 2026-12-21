// The native mic keeps the opening in its existing queue until the selected
// transport is ready. This transport never creates an RTP sender.
(function(){
  const $=id=>document.getElementById(id);
  const title=spec=>spec.transport==='gemini_ws' ? 'Gemini Live' :
    spec.model_id.endsWith('-mini') ? 'ChatGPT Realtime Mini' : 'ChatGPT Realtime';
  window.evaVoiceChoice=rt=>({
    model:rt?.selected_model || rt?.model || 'gpt-realtime-2.1',
    voice:rt?.selected_voice || rt?.voice || '',
    gemini:rt?.transport==='gemini_ws' || (!rt?.transport && (rt?.selected_model || rt?.model || '').startsWith('gemini'))
  });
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
  window.evaLivePeer=(ctx,client,onError,android=false)=>{
    if (!window.isSecureContext) throw Error('Open Eva via HTTPS om te praten.');
    return window.evaWallLiveTransport(ctx,client,onError,android);
  };
  window.evaWallLiveTransport = function(ctx, client, onError, android=false) {
    const dc=Object.assign(new EventTarget(),{readyState:'connecting',send(){},close:dispose});
    const pc=Object.assign(new EventTarget(),{close:dispose,connectionState:'connecting',addTrack(){},channel:dc});
    let socket, closed=false, active, rejectStart, stream, deadline;
    const queued=[];
    const stats=pc.evaLiveStats={live_inputs:0,live_starts:0,live_finishes:0,live_resets:0};
    const controller=new AbortController();
    pc.signal=controller.signal;
    function dispose(){
      if (closed) return;
      closed=true; clearTimeout(deadline); queued.length=0; controller.abort();
      dc.readyState=pc.connectionState='closed';
      dc.dispatchEvent(new Event('close'));
      pc.dispatchEvent(new Event('connectionstatechange'));
      rejectStart?.(Error('De spraakverbinding is gesloten.'));
      socket?.close();
      stream?.getTracks().forEach(t=>t.stop());
    }
    function fail(message){
      if (closed) return;
      dispose();
      onError(message || 'De verbinding met Gemini Live is gestopt.');
    }
    function emit(type, payload={}){
      dc.onmessage?.({data:JSON.stringify({type,...payload})});
    }
    function receive(m){
      if (m.type==='reset') {
        stats.live_resets++;
        active=null;
        pc.resetLiveTurn?.();
        return;
      }
      if (m.type==='input'){
        if (!active){
          stats.live_inputs++;
          active={id:m.id,caption:'',words:''};
          emit('turn.created',{turn:{role:'user',id:m.id}});
        }
        if (m.id===active.id && !active.final) active.words+=m.text;
        if (m.id===active.id && !active.final)
          emit('input_transcript.added',{turn_id:m.id,delta:m.text});
        return;
      }
      if (!active || active.id!==m.id) return;
      const answer='gem_'+m.id;
      if (m.type==='final' && !active.final){
        active.final=true;
        active.core=m.handoff;
        if (active.core) pc.cancelLiveAudio?.();
        emit('turn.done',{turn:{role:'user',id:m.id,transcript:m.text},handoff:m.handoff});
      }
      if (active.core) {
        if (m.type==='end') active=null;
        return;
      }
      if (m.type==='pcm') {
        if (!active.started) {
          stats.live_starts++;
          active.started=true;
          emit('turn.created',{turn:{role:'assistant',id:answer}});
        }
        pc.liveAudio(answer,m.blocks,m.id,active.words);
      }
      if (m.type==='caption') {
        active.caption+=m.text;
        if (active.started) emit('output_transcript.added',{turn_id:answer,delta:m.text});
      }
      if (m.type==='end') {
        const previous=active;
        active=null;
        if (previous.started) pc.finishLiveAudio(answer,()=>{
          if (closed) return;
          stats.live_finishes++;
          emit('turn.done',{turn:{role:'assistant',id:answer,transcript:previous.caption}});
        });
      }
    }
    pc.connect=signal=>new Promise((resolve,reject)=>{
      rejectStart=reject;
      signal.addEventListener('abort',dispose,{once:true});
      const scheme=location.protocol==='http:'?'ws:':'wss:';
      deadline=setTimeout(()=>fail('Gemini Live reageert niet op tijd.'),10000);
      socket=new WebSocket(scheme+'//'+location.host+'/internal/v1/appliance/living/realtime/wall-live?client_id='+encodeURIComponent(client)+(android?'&surface=android':''));
      socket.onclose=()=>fail();
      socket.onmessage=({data})=>{
        if (closed) return;
        try {
          const m=JSON.parse(data);
          if (m.type==='selection_changed') return fail('Het spraakmodel is gewijzigd. Open een nieuw gesprek.');
          if (m.type==='unavailable') return fail('De Gemini-sleutel is niet actief in de kluis.');
          if (m.type==='ready' && dc.readyState==='connecting') {
            clearTimeout(deadline); rejectStart=null;
            resolve({ok:true,data:m});
          } else receive(m);
        } catch (_) {fail('De audiostroom van Gemini is onderbroken.');}
      };
    });
    pc.activate=()=>{
      if (closed) return;
      pc.connectionState='connected';
      dc.readyState='open';
      const destination=ctx.createMediaStreamDestination();
      pc.liveOutput=destination;
      stream=destination.stream;
      pc.ontrack({streams:[stream],track:stream.getAudioTracks()[0]});
      dc.onopen();
      emit('session.started');
      for (const frame of queued.splice(0)) pc.feed(frame);
    };
    pc.feed=frame=>{
      if (closed) return;
      if (dc.readyState==='connecting') {
        if (queued.length>=500) return fail();
        queued.push(frame.slice()); return;
      }
      if (socket.readyState!==1 || socket.bufferedAmount>128000) return fail();
      socket.send(frame);
    };
    return pc;
  };
})();

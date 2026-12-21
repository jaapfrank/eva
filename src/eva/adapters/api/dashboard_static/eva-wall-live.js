// The native mic keeps the opening in its existing queue until the selected
// transport is ready. This transport never creates an RTP sender.
(function(){
  const $=id=>document.getElementById(id);
  window.evaWallStartTrial = start=>{
    for (const id of ['wall-start-live','wall-start-chat']) {
      const button=$(id);
      if (button) button.onclick=()=>{ if (window.evaNativeMic) start(id==='wall-start-live'); };
    }
  };
  window.evaWallVoiceSettings = snapshot=>{
    const rv = (snapshot && snapshot.realtime_voice) || {};
    const trial=$('wall-live-trial');
    if (trial) trial.hidden=!(window.evaNativeMic && window.evaWallLiveTransport && location.protocol==='https:');
    const vSel = $('wall-voice-sel');
    if (vSel) {
      const voiceHints = {
        juniper: 'juniper · Warm & natuurlijk',
        sol: 'sol · Helder & energiek',
        vale: 'vale · Rustig & zacht',
        breeze: 'breeze · Licht & vriendelijk',
        cove: 'cove · Diep & kalm',
        spruce: 'spruce · Helder & zakelijk',
        ember: 'ember · Warm & expressief',
        maple: 'maple · Zacht & vrolijk',
        arbor: 'arbor · Rustig & laag'
      };
      const voices = Array.isArray(rv.voices) && rv.voices.length
        ? rv.voices
        : ['juniper', 'sol', 'vale', 'breeze', 'cove', 'spruce', 'ember', 'maple', 'arbor'];
      const curVoice = rv.voice || 'juniper';
      vSel.replaceChildren(...voices.map(v=>new Option(voiceHints[v] || v,v,false,v===curVoice)));
    }
    if ($('wall-voice-msg')) $('wall-voice-msg').textContent = '';
  };
  window.evaWallLiveTransport = function(ctx, client, onError) {
    const dc=Object.assign(new EventTarget(),{readyState:'connecting',send(){},close:dispose});
    const pc=Object.assign(new EventTarget(),{close:dispose,connectionState:'connecting',addTrack(){},channel:dc});
    let socket, closed=false, active, rejectStart, stream;
    function dispose(){
      if (closed) return;
      closed=true;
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
        active=null;
        pc.resetLiveTurn?.();
        return;
      }
      if (m.type==='input'){
        if (!active){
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
          if (!closed) emit('turn.done',{turn:{role:'assistant',id:answer,transcript:previous.caption}});
        });
      }
    }
    pc.connect=signal=>new Promise((resolve,reject)=>{
      rejectStart=reject;
      signal.addEventListener('abort',dispose,{once:true});
      socket=new WebSocket('wss://'+location.host+'/internal/v1/appliance/living/realtime/wall-live?client_id='+encodeURIComponent(client));
      socket.onclose=()=>fail();
      socket.onmessage=({data})=>{
        if (closed) return;
        try {
          const m=JSON.parse(data);
          if (m.type==='unavailable') return fail('De Gemini-proefsleutel ontbreekt in de kluis.');
          if (m.type==='ready' && dc.readyState==='connecting') {
            rejectStart=null;
            resolve({ok:true,data:m});
          } else receive(m);
        } catch (_) {fail('De audiostroom van Gemini is onderbroken.');}
      };
    });
    pc.activate=()=>{
      if (closed) return;
      pc.connectionState='connected';
      dc.readyState='open';
      stream=ctx.createMediaStreamDestination().stream;
      pc.ontrack({streams:[stream],track:stream.getAudioTracks()[0]});
      dc.onopen();
      emit('session.started');
    };
    pc.feed=frame=>{
      if (closed) return;
      if (socket.readyState!==1 || socket.bufferedAmount>128000) return fail();
      socket.send(frame);
    };
    return pc;
  };
})();

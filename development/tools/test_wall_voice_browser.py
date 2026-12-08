"""Run an isolated Chromium rehearsal of the wall opening with synthetic local WebRTC.

No household routes, model credentials, network peers or physical input are used.
"""

from __future__ import annotations

from pathlib import Path
import json
import runpy
import os
# Playwright is installed only by the dedicated Chromium fixture job.
from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
repo=Path(__file__).resolve().parents[2]
p=repo/'src/eva/adapters/api/wall_dashboard_html.py'
payload=runpy.run_path(str(p))['WALL_DASHBOARD_HTML']
assert payload.count('  /* Boot */') == 1
payload=payload.replace('  /* Boot */','  window.wallFixture = {wake: handleWallWakeTrigger, start: startWallLiveCall, stop: stopWallLiveCall};\n  /* Boot */')
injection=r"""
window.fake = {mics:0,offers:0,prompts:[],tracks:[],abortedOffers:0};
const Original = window.RTCPeerConnection;
window.RTCPeerConnection = class extends Original { constructor() {super({iceServers:[]});} };
const originalFetch=window.fetch.bind(window);
const mic=navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
navigator.mediaDevices.getUserMedia=async (...args)=>{
  window.fake.mics++;
  if(window.fake.hold) await window.fake.hold;
  const stream=await mic(...args);
  window.fake.tracks.push(...stream.getAudioTracks());
  return stream;
};
window.fetch=async (input,params)=>{
  if(String(input).endsWith('/webrtc')){
    const n=++window.fake.offers;
    if(window.fake.stallSignaling) {
      return new Promise((resolve,reject) => {
        window.fake.releaseSignal=() => resolve(new Response('{}',{status:502}));
        params.signal?.addEventListener('abort', () => {
          window.fake.abortedOffers++;
          if(!window.fake.lateFailure) reject(new DOMException('Aborted','AbortError'));
        }, {once:true});
      });
    }
    const {offer_sdp}=JSON.parse(params.body), pc=new Original({iceServers:[]}), ctx=new AudioContext(), out=ctx.createMediaStreamDestination();
    const tone=ctx.createOscillator(), gain=ctx.createGain();
    gain.gain.value=0; tone.connect(gain); gain.connect(out); tone.start(); await ctx.resume();
    const track=out.stream.getAudioTracks()[0];
    if(window.fake.streamless) pc.addTrack(track); else pc.addTrack(track,out.stream);
    pc.ondatachannel = ({channel})=>{
      channel.onopen=()=>setTimeout(()=>{if(channel.readyState==='open') channel.send(JSON.stringify({type:'session.started'}));}, window.fake.delay||0);
      channel.onmessage=({data})=>{
        const msg=JSON.parse(data);
        if(msg.channel==='speakable'){
          window.fake.prompts.push(msg.content[0].text);
          channel.send(JSON.stringify({type:'turn.created', turn:{role:'assistant'}}));
          gain.gain.setValueAtTime(0.35,ctx.currentTime);
          gain.gain.setValueAtTime(0,ctx.currentTime+.5);
        }
      };
    };
    await pc.setRemoteDescription({type:'offer',sdp:offer_sdp});
    await pc.setLocalDescription(await pc.createAnswer());
    if(pc.iceGatheringState!=='complete'){
      await new Promise(resolve=>{pc.addEventListener('icegatheringstatechange',()=>{if(pc.iceGatheringState==='complete')resolve()});});
    }
    return new Response(JSON.stringify({answer_sdp:pc.localDescription.sdp,protocol:'codex_v3',session_id:'fixture-'+n}),{status:200});
  }
  return originalFetch(input,params);
};
window.monitorReply = () => {
  const started=performance.now(), until=started+9000;
  let ctx, analyser, source, samples;
  return new Promise((ok,fail)=>{
    const step=()=>{
      if(performance.now()>until){fail(new Error('No audio energy in wall playback stream'));return;}
      const el=document.getElementById('wall-rt-audio');
      if(!analyser && el.srcObject && !el.paused){
        ctx=new AudioContext(); source=ctx.createMediaStreamSource(el.srcObject);
        analyser=ctx.createAnalyser(); analyser.fftSize=1024; source.connect(analyser);
        samples=new Float32Array(analyser.fftSize);
      }
      if(analyser){
        analyser.getFloatTimeDomainData(samples);
        const rms=Math.sqrt(samples.reduce((v,s)=>v+s*s,0)/samples.length);
        if(rms>0.015){const ms=performance.now()-started;ctx.close();ok(Math.round(ms));return;}
      }
      setTimeout(step,12);
    }; step();
  });
};
"""
with sync_playwright() as pw:
    with pw.chromium.launch(executable_path=os.environ.get('EVA_FIXTURE_CHROMIUM'), args=['--no-sandbox','--disable-dev-shm-usage','--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream','--autoplay-policy=no-user-gesture-required']) as b:
        def local(route):
            path=route.request.url.split('127.0.0.1:8765',1)[-1]
            if path=='/wand':
                route.fulfill(status=200,content_type='text/html',body=payload)
            elif path.endswith('.js'):
                route.fulfill(status=200,content_type='application/javascript',body='')
            else:
                route.fulfill(status=200,content_type='application/json',body=json.dumps({'config':{'wake_word_enabled':False},'language':'nl-NL'}))
        def open_wall():
            page=b.new_page()
            page.add_init_script(injection)
            page.route('**/*',local)
            page.goto('http://127.0.0.1:8765/wand')
            page.wait_for_function('window.wallFixture')
            return page
        page=open_wall()
        page.clock.install()
        page.evaluate("() => {fake.stallSignaling=true; wallFixture.start({wokenByVoice:true,initialPrompt:'eerste aanvraag'});}")
        page.wait_for_function("() => fake.offers===1 && fake.tracks.length===1")
        page.clock.fast_forward(11000)
        stalled=page.evaluate('''() => ({
          aborted:fake.abortedOffers, track:fake.tracks[0].readyState,
          status:document.getElementById('eva-voice-status').textContent
        })''')
        assert stalled['aborted']==1 and stalled['track']=='ended' and 'duurde te lang' in stalled['status'],stalled
        page.close()
        page=open_wall()
        page.evaluate("() => {fake.stallSignaling=true; fake.lateFailure=true; wallFixture.start({initialPrompt:'oude aanvraag'});}")
        page.wait_for_function("() => fake.offers===1 && fake.tracks.length===1")
        page.evaluate('''() => {
          const releaseOld=fake.releaseSignal;
          wallFixture.stop('test only'); wallFixture.start({wokenByVoice:true,initialPrompt:'verse poging'});
          releaseOld();
        }''')
        page.wait_for_function("() => fake.offers===2 && fake.tracks.length===2")
        late=page.evaluate('''() => ({
          oldTrack:fake.tracks[0].readyState, newTrack:fake.tracks[1].readyState, requests:fake.offers,
          status:document.getElementById('eva-voice-status').textContent
        })''')
        assert late['oldTrack']=='ended' and late['newTrack']=='live' and 'Verbinden' in late['status'], late
        page.evaluate("wallFixture.stop('test only')")
        if os.environ.get('EVA_FIXTURE_SIGNALING_ONLY') == '1':
            print(json.dumps({'signalingTimeout':stalled,'lateResponseRetry':late},ensure_ascii=False),flush=True)
            raise SystemExit(0)
        page.goto('http://127.0.0.1:8765/wand')
        page.wait_for_function('window.wallFixture')
        basic=page.evaluate("""async () => {
          fake.delay=100;
          const cold=monitorReply(); wallFixture.start({wokenByVoice:true,initialPrompt:'hallo koud'});
          const coldMs=await cold;
          wallFixture.stop('test only'); await new Promise(r=>setTimeout(r,200));
          fake.streamless=true;
          const warm=monitorReply(); wallFixture.start({wokenByVoice:true,initialPrompt:'hallo warm'});
          return {coldMs,streamlessMs:await warm,prompts:[...fake.prompts]};
        }""")
        assert basic['prompts']==['hallo koud','hallo warm'],basic
        page.goto('http://127.0.0.1:8765/wand')
        page.wait_for_function('window.wallFixture')
        race=page.evaluate("""async () => {
          fake.delay=120;
          let release; fake.hold=new Promise(r=>{release=r});
          wallFixture.wake('eerste hallo');
          await new Promise(r=>setTimeout(r,1550));
          wallFixture.wake('dubbele hallo');
          const recorded=fake.mics;
          const listen=monitorReply();
          release();
          let ms=null; try { ms=await listen } catch(e) { }
          return {mic:recorded, offers:fake.offers, prompts:[...fake.prompts], audioAfterMicReleasedMs:ms};
        }""")
        print(json.dumps({'signalingTimeout':stalled,'lateResponseRetry':late,'basic':basic,'duplicate':race},ensure_ascii=False),flush=True)
        assert race['mic']==1 and race['offers']==1 and race['prompts']==['eerste hallo'] and race['audioAfterMicReleasedMs'] is not None, race

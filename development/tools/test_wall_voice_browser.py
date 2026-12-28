"""Run an isolated Chromium rehearsal of the wall opening with synthetic local WebRTC.

Replays a checked-in synthetic utterance across real peer connections. No
household routes, model credentials, external peers or physical input are used.
The local display test uses the synthetic "Hé Eva, hoe laat is het?" fixture.
EVA_FIXTURE_WAKE_PCM may override it with synthetic 16 kHz mono signed PCM16 LE.
"""

from __future__ import annotations

from pathlib import Path
import base64
import hashlib
import json
import runpy
import os
# Playwright is installed only by the dedicated Chromium fixture job.
from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
from tests.native_runtime import prepare_native_tests

prepare_native_tests()

repo=Path(__file__).resolve().parents[2]
clip = repo / 'development/evidence/product/subscription-voice-20261013/synthetic-eva.wav'
clip_bytes = clip.read_bytes()
assert hashlib.sha256(clip_bytes).hexdigest() == '11a58e13bf7c712c9c1950c8b808a28a20934a7f58561834bf501617a01ff057'
def instrument_wall(raw_html):
    assert raw_html.count('  /* Boot */') == 1
    return raw_html.replace('  /* Boot */',
        '  window.wallFixture = {wake: handleWallWakeTrigger, start: startWallLiveCall, stop: stopWallLiveCall};\n  /* Boot */')


p=repo/'src/eva/adapters/api/wall_dashboard_html.py'
payload=instrument_wall(runpy.run_path(str(p))['WALL_DASHBOARD_HTML'])
injection=r"""
window.fake = {mics:0,offers:0,prompts:[],tracks:[],abortedOffers:0,replies:[]};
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
    const bytes=Uint8Array.from(atob(window.fixtureSpeech), byte=>byte.charCodeAt(0));
    const reply=await ctx.decodeAudioData(bytes.buffer);
    if (fake.receiveOpening) await fake.receiveOpening(pc,ctx,out,reply);
    if (fake.audioTap) {
      pc.ontrack=({track})=>{
        const src=ctx.createMediaStreamSource(new MediaStream([track]));
        const analyser=ctx.createAnalyser();
        src.connect(analyser);
        const samples=new Float32Array(512);
        fake.meter=setInterval(()=>{
          analyser.getFloatTimeDomainData(samples);
          if(samples.some(x=>Math.abs(x)>0.015)) fake.voicedTicks++;
        },20);
      };
    }
    await ctx.resume();
    const track=out.stream.getAudioTracks()[0];
    if(window.fake.streamless) pc.addTrack(track); else pc.addTrack(track,out.stream);
    pc.ondatachannel = ({channel})=>{
      fake.rtc = channel;
      channel.onopen=()=>setTimeout(()=>{if(channel.readyState==='open') channel.send(JSON.stringify({type:'session.started'}));}, window.fake.delay||0);
      channel.onmessage=async ({data})=>{
        const msg=JSON.parse(data);
        if(msg.channel==='speakable'){
          window.fake.prompts.push(msg.content[0].text);
          channel.send(JSON.stringify({type:'turn.created', turn:{role:'assistant'}}));
          let speech=reply;
          if(window.fixtureSources){
            const r=await originalFetch('/__fixture_voice', {
              method:'POST', headers:{'Content-Type':'application/json'},
              body:JSON.stringify({question:msg.content[0].text}),
            });
            if(!r.ok) return;
            speech=await ctx.decodeAudioData(await r.arrayBuffer());
          }
          setTimeout(()=>{
            if(channel.readyState!=='open' || window.fake.suppressClip) return;
            const source=ctx.createBufferSource();
            source.buffer=speech;
            source.connect(out);
            window.fake.replies.push(performance.now());
            source.start();
          }, 120);
        }
      };
    };
    await pc.setRemoteDescription({type:'offer',sdp:offer_sdp});
    await pc.setLocalDescription(await pc.createAnswer());
    if(pc.iceGatheringState!=='complete'){
      await new Promise(resolve=>{pc.addEventListener('icegatheringstatechange',()=>{if(pc.iceGatheringState==='complete')resolve()});});
    }
    return new Response(JSON.stringify({answer_sdp:pc.localDescription.sdp,backend:fake.backend || (window.EvaDisplayNative?'chatgpt_codex_webrtc':'fixture'),protocol:'codex_v3',session_id:fake.sessionId || 'fixture-'+n}),{status:200});
  }
  return originalFetch(input,params);
};
window.monitorReply = (maxWaitMs=9000) => {
  const started=performance.now(), until=started+maxWaitMs;
  const expectedReply=window.fake.replies.length;
  let ctx, analyser, source, samples, first=null, windows=0;
  return new Promise((ok,fail)=>{
    const step=()=>{
      if(performance.now()>until){
        ctx?.close();
        fail(new Error('No sustained synthetic speech in wall playback stream'));
        return;
      }
      const el=document.getElementById('wall-rt-audio');
      if(!analyser && el.srcObject && !el.paused && !el.muted && el.volume>0){
        ctx=new AudioContext(); source=ctx.createMediaStreamSource(el.srcObject);
        analyser=ctx.createAnalyser(); analyser.fftSize=1024; source.connect(analyser);
        samples=new Float32Array(analyser.fftSize);
      }
      if(analyser){
        analyser.getFloatTimeDomainData(samples);
        const rms=Math.sqrt(samples.reduce((v,s)=>v+s*s,0)/samples.length);
        if(rms>0.012){
          const now=performance.now();
          const sent=window.fake.replies[expectedReply];
          if(sent===undefined || now<sent || el.paused || el.muted || el.volume<=0){
            ctx.close();
            fail(new Error('Unexpected audio before expected reply or outside playable state'));
            return;
          }
          first??=now;
          if(++windows===4){
            ctx.close();
            ok({firstAudioMs:Math.round(first-started),fromReplayMs:Math.round(first-sent)});
            return;
          }
        }
      }
      setTimeout(step,12);
    }; step();
  });
};
"""
if __name__ == '__main__':
    with sync_playwright() as pw:
        with pw.chromium.launch(executable_path=os.environ.get('EVA_FIXTURE_CHROMIUM'), args=['--no-sandbox','--disable-dev-shm-usage','--audio-buffer-size=480','--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream','--autoplay-policy=no-user-gesture-required']) as b:
            verify_display_wake = runpy.run_path(str(Path(__file__).with_name("wall_local_wake_fixture.py")))["verify_display_wake"]
            wake_pcm = os.environ.get("EVA_FIXTURE_WAKE_PCM") or repo / "native/eva-wake-wall/synthetic-hey-eva.pcm"
            verify_display_wake(b, Path(wake_pcm), clip_bytes, injection)
            def snapshot(wake):
                return {"config": {"wake_word_enabled": wake}, "language": "nl-NL",
                        "realtime_voice": {"model": "gpt-realtime-2.1", "voice": "marin"}}

            def local(route):
                path=route.request.url.split('127.0.0.1:8765',1)[-1]
                if path=='/wand':
                    route.fulfill(status=200,content_type='text/html',body=payload)
                elif path.split('?', 1)[0].endswith('/eva-wall-live.js'):
                    route.fulfill(path=p.parent/'dashboard_static'/'eva-wall-live.js',content_type='application/javascript')
                elif path.endswith('.js'):
                    route.fulfill(status=200,content_type='application/javascript',body='')
                else:
                    route.fulfill(status=200,content_type='application/json',body=json.dumps(snapshot(False)))
            def wait_for_choice(page):
                page.wait_for_function(
                    "window.wallFixture && document.getElementById('wall-engine').dataset.engine === 'chatgpt'",
                    timeout=5000,
                )

            def open_wall():
                page=b.new_page()
                encoded = json.dumps(base64.b64encode(clip_bytes).decode('ascii'))
                page.add_init_script(f'window.fixtureSpeech = {encoded};\n' + injection)
                page.route('**/*',local)
                page.goto('http://127.0.0.1:8765/wand')
                wait_for_choice(page)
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
            wait_for_choice(page)
            basic=page.evaluate("""async () => {
              fake.delay=100;
              const cold=monitorReply(); wallFixture.start({wokenByVoice:true,initialPrompt:'hallo koud'});
              const coldSpeech=await cold;
              wallFixture.stop('test only'); await new Promise(r=>setTimeout(r,200));
              fake.streamless=true;
              const warm=monitorReply(); wallFixture.start({wokenByVoice:true,initialPrompt:'hallo warm'});
              return {coldSpeech,streamlessSpeech:await warm,prompts:[...fake.prompts],replies:fake.replies.length};
            }""")
            assert basic['prompts']==['hallo koud','hallo warm'] and basic['replies']==2,basic
            page.goto('http://127.0.0.1:8765/wand')
            wait_for_choice(page)
            page.evaluate("() => {fake.suppressClip=true; wallFixture.start({initialPrompt:'stiltecontrole'});}")
            page.wait_for_function("() => fake.prompts.length===1 && !document.getElementById('wall-rt-audio').paused")
            silent=page.evaluate("""async () => {
              try { await monitorReply(600); return false; }
              catch (err) { return String(err).includes('No sustained synthetic speech') && fake.replies.length===0; }
            }""")
            assert silent, 'A connected but silent track must not pass the audio check'
            page.goto('http://127.0.0.1:8765/wand')
            wait_for_choice(page)
            race=page.evaluate("""async () => {
              fake.delay=120;
              let release; fake.hold=new Promise(r=>{release=r});
              wallFixture.wake('eerste hallo');
              await new Promise(r=>setTimeout(r,1550));
              wallFixture.wake('dubbele hallo');
              const recorded=fake.mics;
              const listen=monitorReply();
              release();
              const speech=await listen;
              return {mic:recorded, offers:fake.offers, prompts:[...fake.prompts], speechAfterMicReleased:speech, replies:fake.replies.length};
            }""")
            print(json.dumps({'signalingTimeout':stalled,'lateResponseRetry':late,'basic':basic,'silentTrackRejected':silent,'duplicate':race},ensure_ascii=False),flush=True)
            assert race['mic']==1 and race['offers']==1 and race['prompts']==['eerste hallo'] and race['replies']==1, race
            page.close()
            # Real wall JS, hardware-rate audio graph and WebRTC, synthetic microphone and local STT.
            page=b.new_page()
            errors=[]
            page.on("pageerror", lambda e: errors.append(str(e)))
            encoded = json.dumps(base64.b64encode(clip_bytes).decode("ascii"))
            page.add_init_script(f'window.fixtureSpeech = {encoded};\n' + injection + r"""
              // The ordinary browser still uses server approval and a partial request.
              window.SpeechRecognition = window.webkitSpeechRecognition = undefined;
              const previousFetch = window.fetch;
              const ctx = new AudioContext({sampleRate:48000}), output = ctx.createMediaStreamDestination();
              const tone = ctx.createOscillator(), level = ctx.createGain();
              level.gain.value = 0;
              tone.connect(level); level.connect(output); tone.start();
              navigator.mediaDevices.getUserMedia = async () => {
                fake.mics++; fake.source = output.stream.clone(); await ctx.resume();
                return fake.source;
              };
              fake.burst = (ms, freq) => {
                tone.frequency.value = freq;
                level.gain.value = 0.19;
                setTimeout(() => { level.gain.value = 0; }, ms);
              };
              const add = RTCPeerConnection.prototype.addTrack;
              RTCPeerConnection.prototype.addTrack = function(track, stream) {
                fake.uplink = track;
                return add.call(this, track, stream);
              };
              fake.delay = 250;
              fake.suppressClip = true;
              fake.checks = 0; fake.transcriptions = [];
              window.fetch = async (url, opts) => {
                if (String(url).endsWith('/wake-check')) {
                  fake.checks++;
                  fake.burst(1100, 620);
                  await new Promise(resolve => setTimeout(resolve, 400));
                  return Response.json({ok:true, detected:true, remainder_nl:'zet de'});
                }
                if (String(url).endsWith('/stt')) {
                  const raw = atob(JSON.parse(opts.body).audio_pcm_b64);
                  const pcm = new Int16Array(Uint8Array.from(raw, c => c.charCodeAt(0)).buffer);
                  fake.transcriptions.push(pcm.filter(x => Math.abs(x) > 500).length);
                  if (fake.uplink.enabled) throw new Error('Unmuted during STT');
                  if (fake.tapTest) return Response.json({ok:true, transcript:'hoe laat is het'});
                  if (fake.transcriptions.length === 1) {
                    fake.burst(450, 520);
                    await new Promise(resolve => setTimeout(resolve, 350));
                    return Response.json({ok:true, transcript:'lamp aan'});
                  }
                  return Response.json({ok:true, transcript:'lamp aan, nee uit'});
                }
                return previousFetch(url,opts);
              };
            """)
            def wall_assets(route):
                name=route.request.url.rsplit('/',1)[-1]
                if name in ('eva-voice.js','vad-worklet.js'):
                    route.fulfill(path=p.parent/'dashboard_static'/name,content_type='application/javascript')
                elif name == 'eva-wake-local.js':
                    # The separate real-worker test rejects this tone. Use a deterministic
                    # decision here to isolate opening, replay and microphone reuse.
                    route.fulfill(content_type='application/javascript', body="""
                      onmessage = ({data:{id,pcm}}) => {
                        if (!(pcm instanceof Int16Array)) throw Error('expected PCM16');
                        postMessage({id, detected:pcm.some(x=>Math.abs(x)>1000)});
                      };
                      postMessage({ready:true});
                    """)
                elif name.endswith('snapshot'):
                    route.fulfill(json=snapshot(True))
                else:
                    local(route)
            page.route('**/*',wall_assets)
            page.goto('http://127.0.0.1:8765/wand')
            wait_for_choice(page)
            page.wait_for_function("() => fake.mics === 1 && document.getElementById('wake-toggle-btn').classList.contains('on')",timeout=6000)
            page.evaluate("() => fake.burst(540, 440)")
            page.wait_for_function("() => fake.prompts.length > 0",timeout=10000)
            got=page.evaluate("""() => {
              if (!fake.uplink.enabled) throw new Error('Uplink remained muted');
              wallFixture.stop();
              return [fake.mics,fake.offers,fake.checks,fake.transcriptions,fake.prompts,fake.source.active];
            }""")
            print('Wall wake handover',got,errors,flush=True)
            assert not errors and got[:3]==[1,1,1] and got[4:]==[['zet de lamp aan, nee uit'],True],got
            assert len(got[3])==2 and got[3][0]>14000 and got[3][1]>got[3][0]+4800,got
            # Keep speaking over a real press/release, then repeat with the sentinel disabled.
            for cold in (False, True):
                if cold:
                    page.locator('#wake-toggle-btn').click()
                page.evaluate("""() => {
                  fake.delay=1100;
                  fake.prompts.length=0;
                  fake.transcriptions.length=0;
                  fake.tapTest=true;
                }""")
                box=page.locator('#eva-orb-btn').bounding_box()
                assert box
                page.mouse.move(box['x']+box['width']/2,box['y']+box['height']/2)
                page.mouse.down()
                if not cold:
                    page.evaluate("() => fake.burst(650, 540)")
                    page.wait_for_timeout(270)
                page.mouse.up()
                if cold:
                    page.wait_for_function("() => fake.mics===2")
                    page.evaluate("() => fake.burst(650, 540)")
                page.wait_for_function('() => fake.prompts.length > 0',timeout=6500)
                data=page.evaluate("""() => {
                  wallFixture.stop();
                  return [fake.mics,fake.transcriptions,fake.prompts];
                }""")
                print('Tap while connecting',cold,data,flush=True)
                assert data[0]==1+int(cold) and len(data[1])==1 and data[1][0]>7500
                assert data[2]==['hoe laat is het'] and not errors

            # A non-Codex backend still receives its opening as text and reuses the same microphone.
            page=b.new_page()
            errors=[]
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.add_init_script(f'window.fixtureSpeech = {encoded};\n' + injection + r"""
              window.EvaDisplayNative = { getAppVersion: () => '2.3.1' };
              const ctx = new AudioContext({sampleRate:48000}), output = ctx.createMediaStreamDestination();
              navigator.mediaDevices.getUserMedia = async () => {
                fake.mics++; fake.source = output.stream.clone(); await ctx.resume(); return fake.source;
              };
              fake.burst = (seconds) => {
                const osc=ctx.createOscillator(); osc.connect(output);
                fake.ended=false; osc.onended=()=>{fake.ended=true;};
                osc.start(); osc.stop(ctx.currentTime+seconds);
              };
              // Force the legacy WebView fallback here. The other display fixtures use AudioWorklet.
              window.AudioWorkletNode=undefined;
              fake.backend='fixture';
              fake.blocks=[]; fake.processors=0; fake.other=0; fake.handoffs=0;
              const create=AudioContext.prototype.createScriptProcessor;
              AudioContext.prototype.createScriptProcessor=function(...args){
                fake.processors++; return create.apply(this,args);
              };
              const swap=RTCRtpSender.prototype.replaceTrack;
              RTCRtpSender.prototype.replaceTrack = async function(track) {
                if (!fake.audioTap) {fake.other++;throw Error('unnecessary replay');}
                await swap.call(this,track);
                fake.swaps++;fake.lastTrack=track;
              };
              window.WebSocket=class {constructor(){fake.other++;throw Error("unexpected socket");}};
              const oldFetch = window.fetch;
              window.fetch = async (url, opts) => {
                if (String(url).endsWith('/wake-check')) {fake.other++; throw Error('unexpected remote check');}
                if (String(url).endsWith('/local-wake')) {
                  fake.handoffs++; fake.prefix = !fake.ended;
                  return Response.json({ok:true});
                }
                if (String(url).endsWith('/stt')) {
                  fake.blocks.push(atob(JSON.parse(opts.body).audio_pcm_b64).length);
                  if(fake.audioTap) throw Error('unexpected transcription during Realtime tap');
                  return Response.json({ok:true,transcript:fake.blocks.length===1
                    ? 'Hé Eva, zet de lichten in de woonkamer uit' : 'hoe laat is het'});
                }
                return oldFetch(url,opts);
              };
            """)
            page.route('**/*',wall_assets)
            page.goto('http://127.0.0.1:8765/wand')
            wait_for_choice(page)
            page.wait_for_function("() => document.getElementById('wake-toggle-btn').classList.contains('on')")
            page.evaluate("fake.burst(2.2)")
            page.wait_for_function("fake.prompts.length === 1", timeout=6000)
            page.wait_for_timeout(450)
            page.locator('#eva-orb-btn').click()
            page.locator('#eva-orb-btn').click()
            page.evaluate("fake.burst(0.65)")
            page.wait_for_function("fake.prompts.length === 2", timeout=6000)
            page.evaluate('wallFixture.stop()')
            result=page.evaluate("[fake.mics,fake.offers,fake.processors,fake.other,fake.prefix,fake.prompts,fake.blocks,fake.handoffs]")
            assert result[:5]==[1,2,1,0,True] and result[7]==1 and not errors,(result,errors)
            assert result[5]==['zet de lichten in de woonkamer uit','hoe laat is het'],result
            assert len(result[6])==2 and 72500<result[6][0]<83500 and result[6][1]>23000,result
            print('UniFi text fallback wake and tap',result,flush=True)
            # A Realtime tap must send only the original audio, even while the question is ongoing.
            # Start the tone on the actual click. A second Playwright round trip can
            # arrive after the peer is ready, when there is no opening left to replay.
            page.evaluate("""() => {
                fake.backend=null; fake.audioTap=true; fake.delay=250; fake.swaps=0; fake.voicedTicks=0;
                document.getElementById('eva-orb-btn').addEventListener(
                    'click', () => fake.burst(2.38), {once:true});
            }""")
            page.locator('#eva-orb-btn').click()
            page.wait_for_function("fake.ended && fake.swaps===2 && fake.lastTrack.enabled",timeout=9000)
            page.wait_for_timeout(250)
            result=page.evaluate("[fake.mics,fake.offers,fake.processors,fake.other,fake.prompts.length,fake.voicedTicks,fake.handoffs,fake.blocks.length]")
            assert result[:5]==[1,3,1,0,2] and 75<result[5]<145 and result[6:]==[1,2] and not errors,(result,errors)
            print('UniFi direct tap, one verified audio opening and live mic',result,flush=True)
            page.evaluate('clearInterval(fake.meter);wallFixture.stop()')
            page.close()

            # Resuming while Android still owes the previous microphone must not revive the call.
            page=open_wall()
            page.evaluate('''() => {
              fake.hold=new Promise(resolve => fake.release=resolve);
              wallFixture.start();
            }''')
            page.wait_for_function("() => fake.mics===1")
            page.evaluate('''() => {
              window.pauseEvaWallAudio(); window.resumeEvaWallAudio(); fake.release();
            }''')
            page.wait_for_function("() => fake.tracks.length===1 && fake.tracks[0].readyState==='ended'",timeout=5000)
            assert page.evaluate('fake.offers')==0

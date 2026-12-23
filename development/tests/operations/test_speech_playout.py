"""Exercise the actual WebRTC handlers offline with a synthetic browser clock."""

import json
import re
from pathlib import Path

import pytest

from tests.operations.test_voice_turn_delivery import STAGE, WALL, run_js

VOICE = (Path(__file__).resolve().parents[3] / "src/eva/adapters/api/dashboard_static/eva-voice.js").read_text(
    encoding="utf-8"
)


@pytest.mark.parametrize("stage", [True, False], ids=["stage", "wall"])
def test_one_audible_sink_no_mid_sentence_switch_or_late_revival(stage):
    html = STAGE if stage else WALL
    start = html.index("pc.ontrack = ")
    handler = html[start:html.index("\n        };" if stage else "\n    };", start)] + "};"
    run_js("const stage = " + json.dumps(stage) + ";\n" + r"""
const assert = require("node:assert/strict");
const window = global.window = {};
const docListeners = new Set(), stopped = [];
const document = global.document = {
    createElement:()=>({play:async function(){assert.equal(this.muted,true)},pause(){}}),
    addEventListener:(name,fn)=>docListeners.add(fn),
    removeEventListener:(name,fn)=>docListeners.delete(fn),
};
const node = () => ({connect(dest){this.to=dest},disconnect(){this.to=null}});
let clocks = 0;
const ctx = {
    state:"running", resume:async()=>{},
    createMediaStreamSource:node,
    createGain:()=>({...node(),gain:{}}),
    createMediaStreamDestination:()=>({...node(),stream:{getTracks:()=>[{stop(){stopped.push(true)}}]}}),
    createDynamicsCompressor:()=>({...node(),threshold:{},knee:{},ratio:{},attack:{},release:{}}),
    createWaveShaper:node,
};
window.AudioContext = function(){clocks++;return ctx};
const pc={}, wire={}, sharedVoiceWire=wire, sess={}, wallLiveSession=sess;
const activeAnalyser=node(), audioEnabled=true;
let userUnlockedAudio=false, plays=0;
const assignments=[];
const audio={
    get srcObject(){return assignments.at(-1)},
    set srcObject(x){assignments.push(x)},
    play:async()=>{plays++}
};
const $=key=>key.includes("audio")?audio:{};
const remote=()=>({getAudioTracks:()=>[{kind:"audio"}]});
""" + VOICE + "\n" + handler + r"""
const attach=stream=>pc.ontrack({track:{kind:'audio'},streams:[stream]});
const stream=remote();
attach(stream);
const g=audio._evaBoostGraph;
assert.equal(clocks,stage?0:1);
assert.deepEqual(assignments,[g.outStream]);
assert.equal(plays,1);
assert.equal(g.sinkEl.muted,true);
assert.equal(g.sinkEl.srcObject,stream);
assert.equal(g.gain.to,g.comp);
assert.equal(g.comp.to,g.limiter);
assert.equal(g.limiter.to,g.dest);
const curve=g.limiter.curve;
for(let i=0;i<curve.length;i++){
    const x=2*i/(curve.length-1)-1;
    assert.ok(Math.abs(curve[i])<=0.951);
    assert.ok(!i || curve[i]>=curve[i-1]);
    assert.ok(Math.abs(curve[i]+curve[curve.length-i-1])<1e-6);
    if(Math.abs(x)<0.85) assert.ok(Math.abs(curve[i]-x)<1e-6);
}
window.applyEvaSpeechVolume(audio,'webrtc',stream,ctx);
assert.equal(assignments.length,1);
window.setEvaSpeechMuted(audio,true);
assert.equal(audio.muted,true);
window.applyEvaSpeechVolume(audio,'off');
assert.equal(g.limiter.to,null);
assert.equal(stopped.length,1);
ctx.state='suspended';
const fallback=remote();
attach(fallback);
assert.equal(assignments.length,2);
assert.equal(audio.srcObject,fallback);
assert.equal(docListeners.size,1);
ctx.state='running';
const [unlock]=docListeners;
docListeners.clear();
unlock();
assert.equal(audio.srcObject,fallback);
assert.equal(plays,2);
window.applyEvaSpeechVolume(audio,'off');
unlock();
assert.equal(audio._evaBoostGraph,null);
assert.equal(assignments.length,2);
""")


def test_stage_analyser_never_plays_unmuted_raw_sound_after_switching_from_pcm():
    assert "activeAnalyser.connect(ctx.destination)" not in STAGE
    assert re.search(r"src\.connect\(activeAnalyser\);\s+src\.connect\(ctx\.destination\);", STAGE)

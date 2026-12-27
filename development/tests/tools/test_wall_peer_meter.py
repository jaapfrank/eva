"""Known clock, signal length and dropouts for the isolated WebRTC receiver."""
from array import array
from pathlib import Path
from runpy import run_path
import subprocess

import pytest


fixture = run_path(str(Path(__file__).resolve().parents[2] / "tools/wall_local_wake_fixture.py"))


def test_native_meter_preserves_render_quanta_and_exposes_a_gap():
    subprocess.run(["node", "-"], check=True, input=r"""
const assert = require("node:assert/strict");
let Meter, currentFrame = 0;
const chunks = [];
class AudioWorkletProcessor {
    port = {postMessage: (data, transfer) => chunks.push(structuredClone(data, {transfer}))};
}
function registerProcessor(name, processor) { Meter = processor; }
""" + fixture["_PEER_METER"].decode() + r"""
const meter = new Meter();
function render(count) {
    for(let i=0; i<count; i++){
        const samples = Float32Array.from({length:128}, (_,j) => (currentFrame+j)/32768);
        meter.process([[samples]], []);
        currentFrame += 128;
    }
}
render(16);
assert.deepEqual(chunks.map(x=>x.frame), [0,480,960,1440]);
currentFrame += 128;
render(4);
assert.equal(chunks[4].frame, 2176);
for(const {frame,pcm} of chunks){
    assert.equal(pcm.length,480);
    assert.ok(pcm.every((x,j)=>x===frame+j));
}
""", text=True)


def test_native_meter_rejects_lost_or_duplicated_speech():
    samples = array("h", (2000 + (i * 733) % 30000 for i in range(164)))
    sender = b"".join(array("h", [x] * 160).tobytes() for x in samples)
    peer = b"".join(array("h", [x] * 480).tobytes() for x in samples)
    fit = fixture["_opening_fit"]
    assert fit(sender, peer, peer=True) == pytest.approx(1.0)
    for wrong in (peer[9*960:], peer[:-16*960], peer + peer[-9*960:]):
        with pytest.raises(AssertionError, match="80 ms"):
            fit(sender, wrong, peer=True)

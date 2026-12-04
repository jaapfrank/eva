"""Exercise the browser's actual live voice follow-up queue without starting audio."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_busy_live_voice_keeps_one_scoped_followup_until_playback_drains():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed for the real browser queue code")
    root = Path(__file__).resolve().parents[3]
    stage = (root / "src/eva/adapters/api/immersive_stage_html.py").read_text()
    start = stage.index("    const liveReturnQueue = new Map();")
    end = stage.index("    async function pollBackgroundWorkReturns()", start)
    state = """
    const assert = require('node:assert/strict');
    let document = {hidden:false};
    let audioEnabled = true, ttsSpeaking = true, speechGen = 0;
    let liveCallSession = {wire:{dc:{readyState:'open'}}, startedAtMs:Date.now()-400};
    const evaClientId = 'intended-screen', stage = {household:{guest_mode_active:false}};
    const $ = () => ({textContent:''});
    const stripSpokenMarkdown = text => text.trim();
    const spoken = [];
    async function sendExactSpeechOverLiveSession(wire,text) {
      assert.equal(wire,liveCallSession.wire);
      spoken.push(text);
    }
    """
    checks = """
    (async () => {
      const own = {live_followup:true, kind:'work_return', id:'same', text:'Gereed antwoord',
                   target_client_id:evaClientId, created_ms:Date.now()};
      queueLiveVoiceFollowup({...own,id:'wrong-target',target_client_id:'other-screen'});
      queueLiveVoiceFollowup({...own,id:'old-session',created_ms:0});
      queueLiveVoiceFollowup({...own,id:'bad-time',created_ms:undefined});
      queueLiveVoiceFollowup({...own,id:'background',live_followup:false});
      queueLiveVoiceFollowup(own);
      queueLiveVoiceFollowup(own);
      await drainLiveVoiceFollowups();
      assert.equal(liveReturnQueue.size,1);
      assert.deepEqual(spoken,[]);
      ttsSpeaking = false;
      await drainLiveVoiceFollowups();
      await drainLiveVoiceFollowups();
      queueLiveVoiceFollowup(own);
      await drainLiveVoiceFollowups();
      assert.deepEqual(spoken,['Gereed antwoord']);
      queueLiveVoiceFollowup({...own,id:'explicit-stop'});
      speechGen++;
      await drainLiveVoiceFollowups();
      queueLiveVoiceFollowup({...own,id:'closed-call'});
      liveCallSession = null;
      await drainLiveVoiceFollowups();
      assert.equal(liveReturnQueue.size,0);
      assert.deepEqual(spoken,['Gereed antwoord']);
    })().catch(error => { console.error(error); process.exitCode = 1; });
    """
    subprocess.run([node, "-e", state + stage[start:end] + checks], check=True, timeout=10)

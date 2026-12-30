"""One local recognizer per utterance. No model, network or actual microphone."""
import base64
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
import pytest

from eva.adapters.local_tokenizer import native_text
from eva.operations import appliance_setup
from eva.operations.appliance_fastpath import SpeechClip
from tests.api.test_appliance_wizard import _paired_client, _service


ROUTE = "/internal/v1/appliance/living/stt"


def test_native_clip_preserves_padding_and_rejects_noncanonical_speaker_input(tmp_path):
    native = native_text()
    for size in (0, 1, 2, 3, 6398, 6400, 320000, 639999, 640000):
        pcm = b" " * size
        encoded = base64.b64encode(pcm).decode()
        clip = SpeechClip(encoded)
        assert clip.worker_frame() is encoded
        assert clip.pcm == pcm and clip.speaker_input() is clip.pcm
    for invalid in ("A===", "AQ", "AB==", "!@#!", base64.b64encode(bytes(640001)).decode()):
        with pytest.raises(ValueError):
            native.speech_pcm(invalid)

    service = _service(tmp_path)
    for size in (6398, 6401, 320002):
        assert service._observe_verified_speaker_pcm(bytes(size)) is None
    encoded = base64.b64encode(b"\x00\x80" * 3200).decode()
    folded = encoded[:80] + "\r\n" + encoded[80:]
    clip = SpeechClip(folded)
    assert clip.peak == 32768 and clip.worker_frame() == encoded
    assert clip.speaker_input() == folded
    with patch.object(service, "_observe_verified_speaker_pcm") as observe:
        assert service._observe_speaker_pcm_if_valid(folded) is None
        observe.assert_not_called()


def test_hint_and_concurrent_authorized_transcription_share_one_worker(tmp_path, monkeypatch):
    service = _service(tmp_path)
    daemon = service._wake_daemon
    started, release = threading.Event(), threading.Event()
    entered = threading.Event()
    worker = """
import json,sys
print('{"ready":true}', flush=True)
for n,line in enumerate(sys.stdin):
    message = json.loads(line)
    assert n == 0 and message["mode"] == "transcribe" and len(message["pcm_b64"]) == 8536
    print('{"ok":true,"full_text":"Zet het niet uit."}', flush=True)
"""
    pcm = b"\x20\x20" * 3200  # Leading and trailing whitespace are genuine audio bytes.
    payload = {"audio_pcm_b64": base64.b64encode(pcm).decode(), "client_id": "display_synthetic"}
    def start(*, prepare=False):
        assert prepare
        started.set()
        assert release.wait(5)
        return daemon._start_worker([sys.executable, "-c", worker], "test-local")

    real_transcribe = daemon.transcribe_clip
    def transcribe(clip):
        entered.set()
        return real_transcribe(clip)

    spawn = Mock(side_effect=start)
    probe = Mock()
    monkeypatch.setattr(daemon, "_spawn_python_worker_locked", spawn)
    monkeypatch.setattr(daemon, "transcribe_clip", transcribe)
    monkeypatch.setattr(appliance_setup, "start_async_speaker_probe", probe)
    hint = {"prepare": True}
    try:
        with _paired_client(service) as client, ThreadPoolExecutor(max_workers=2) as pool:
            assert client.post(ROUTE, json=hint).status_code == 200
            spawn.assert_not_called()  # Dry run
            service.dry_run_apply = False
            with TestClient(client.app, client=("127.0.0.1", 50100)) as unpaired:
                assert unpaired.post(ROUTE, json=hint).status_code == 401
            assert client.post(ROUTE, json=hint, headers={"origin": "https://other.invalid"}).status_code == 403
            spawn.assert_not_called()
            assert client.post(ROUTE, json=hint).json() == {"ok": True}
            try:
                assert started.wait(3)
                actual = pool.submit(client.post, ROUTE, json=payload)
                assert entered.wait(3)
                assert pool.submit(client.post, ROUTE, json=hint).result(timeout=2).json() == {"ok": True}
                probe.assert_not_called()
            finally:
                release.set()
            result = actual.result(timeout=5).json()
            assert result["transcript"] == "Zet het niet uit." and result["engine"] == "test-local"
            assert all(result[field] >= 0 for field in ("queue_ms", "ready_ms", "decode_ms"))
            assert "pcm" not in str(result) and payload["audio_pcm_b64"] not in str(result)
            probe.assert_called_once_with(service, pcm, client_id=payload["client_id"])
            last = daemon._stt_last_used_mono
            daemon.prepare_transcription()
            assert daemon._stt_last_used_mono == last
            spawn.assert_called_once()
    finally:
        release.set()
        daemon.close()


def test_browser_prepares_only_during_local_speech_then_sends_a_single_full_clip():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed for the real local recording loop")
    stage = (Path(__file__).resolve().parents[3] / "src/eva/adapters/api/immersive_stage_html.py").read_text()
    start = stage.index("      const startLocalVoskVoiceLoop = ")
    end = stage.index("      const isAndroidWebView", start)
    state = """
    const assert = require("node:assert/strict");
    const calls = [], sess = {}, liveCallSession = sess;
    let waveUntil, ttsSpeaking = false, turnBusy = false;
    const subtitle = {};
    const touchConversationActivity = () => {}, syncLiveCallUi = () => {}, $ = () => subtitle;
    const floatTo16BitPcmB64 = (chunks, n) => n;
    const fetch = async (url, opts) => {
        assert.equal(url, "/internal/v1/appliance/living/stt");
        calls.push(JSON.parse(opts.body));
        return {json:async()=>({ok:true})};
    };
    """
    check = """
    startLocalVoskVoiceLoop();
    function feed(n, rms) {
        while (n--) sess.onPcm16Chunk(new Int16Array(320), rms);
    }
    feed(60, 0);
    ttsSpeaking = true;
    feed(50, .1);
    ttsSpeaking = false;
    feed(17, .1);
    assert.deepEqual(calls, []);
    feed(50, .1);
    assert.deepEqual(calls, [{prepare:true}]);
    feed(28, 0);
    assert.deepEqual(calls, [{prepare:true}, {audio_pcm_b64:(67+28)*320}]);
    """
    subprocess.run([node, "-e", state + stage[start:end] + check], check=True, timeout=10)


@pytest.mark.parametrize("end", ["continue", "stop", "replace", "disconnect", "early", "partial"])
def test_local_input_is_bounded_and_never_replayed_after_a_disconnect(end):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed for the real local recording loop")
    stage = (Path(__file__).resolve().parents[3] / "src/eva/adapters/api/immersive_stage_html.py").read_text()
    start = stage.index("      const startLocalVoskVoiceLoop = ")
    stop = stage.index("      const isAndroidWebView", start)
    state = """
    const assert = require("node:assert/strict");
    const calls = [], turns = [], sess = {}, mode = process.argv[1];
    let liveCallSession = sess, waveUntil, ttsSpeaking = false, turnBusy = false;
    const subtitle = {};
    const touchConversationActivity = () => {}, syncLiveCallUi = () => {}, $ = () => subtitle;
    const floatTo16BitPcmB64 = (chunks, n) => n;
    const dispatchUtterance = async text => turns.push(text);
    const fetch = async (url, opts) => {
        const {audio_pcm_b64} = JSON.parse(opts.body);
        if (!audio_pcm_b64) return;
        return new Promise((resolve, reject) => {
            calls.push({samples:audio_pcm_b64, signal:opts.signal, reject,
                        answer:text => resolve({json:async()=>({ok:true, transcript:text})})});
        });
    };
    """
    check = """
    const tick = () => new Promise(resolve => setImmediate(resolve));
    function feed(n, rms) {
        while (n--) sess.onPcm16Chunk(new Int16Array(320), rms);
    }
    startLocalVoskVoiceLoop();
    (async()=>{
        feed(1100, .1); feed(28, 0); // Over 20s, never execute a partial turn.
        feed(480, .1); // No eight-second split.
        assert.equal(calls.length, 0);
        feed(28, 0);
        assert.equal(calls[0].samples, 508*320);
        feed(50, .1);
        if (mode !== "partial") {
            feed(28, 0);
            feed(60, .1); feed(28, 0); // No third retained utterance.
        }
        assert.equal(calls.length, 1);
        if (mode === "stop") {
            sess.cancelLocalSpeech();
            assert.ok(calls[0].signal.aborted);
        }
        if (mode === "replace") liveCallSession = {};
        if (mode === "disconnect") calls[0].reject(new Error("offline"));
        else calls[0].answer(mode === "continue" ? "" : "eerste");
        await tick();
        if (mode === "continue") {
            assert.equal(calls[1].samples, 78*320);
            calls[1].answer("tweede");
            await tick();
            assert.deepEqual(turns, ["tweede"]);
            assert.equal(calls.length, 2);
        } else if (mode === "early" || mode === "partial") {
            assert.match(subtitle.textContent, /nog eens zeggen/);
            if (mode === "partial") { feed(25, .1); feed(28, 0); }
            assert.deepEqual(turns, ["eerste"]);
            assert.equal(calls.length, 1);
            feed(50, .1); feed(28, 0);
            calls[1].answer("opnieuw");
            await tick();
            assert.deepEqual(turns, ["eerste", "opnieuw"]);
        } else {
            assert.deepEqual(turns, []);
            assert.equal(calls.length, 1);
        }
    })().catch(e=>{console.error(e);process.exitCode=1;});
    """
    subprocess.run([node, "-e", state + stage[start:stop] + check, end], check=True, timeout=10)

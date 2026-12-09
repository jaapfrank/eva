"""Unified Wand + 3D Stage voice client, cross-frame bridge, and single-session server dedup."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

import pytest

from eva.operations.appliance_realtime_voice import RealtimeVoiceHub
from eva.operations.appliance_setup import ApplianceSetupService


class _FakeProc:
    def __init__(self) -> None:
        self.pid = -1
        self.terminated = False
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        _ = timeout
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.terminated = True
        self.returncode = -9


class _FakeBridgeLease:
    def __init__(self) -> None:
        self.activated_session: str | None = None
        self.revoked = False

    def activate(self, session_id: str, *, is_worker_alive: Any, lifetime_seconds: float) -> None:
        _ = (is_worker_alive, lifetime_seconds)
        self.activated_session = session_id

    def revoke(self) -> None:
        self.revoked = True


class _FakeWarmWorker:
    def __init__(self) -> None:
        self.proc = _FakeProc()
        self.temp_dir = tempfile.TemporaryDirectory(prefix="eva-test-rt-")
        self.bridge_lease = _FakeBridgeLease()


def test_realtime_hub_replaces_existing_session_for_same_client_id(tmp_path: Path) -> None:
    hub = RealtimeVoiceHub(tmp_path)
    try:
        w1 = _FakeWarmWorker()
        w2 = _FakeWarmWorker()
        w_pocket = _FakeWarmWorker()
        w3 = _FakeWarmWorker()

        hub._register_codex_session("sid_wall_1", w1, client_id="display_abc123")  # type: ignore[arg-type]
        assert list(hub._codex_sessions) == ["sid_wall_1"]
        assert w1.bridge_lease.activated_session == "sid_wall_1"
        assert not w1.bridge_lease.revoked

        # Switching between /wand and 3D Stage reuses the same display client_id -> old session retired!
        hub._register_codex_session("sid_stage_2", w2, client_id="display_abc123")  # type: ignore[arg-type]
        assert list(hub._codex_sessions) == ["sid_stage_2"]
        assert w1.bridge_lease.revoked is True
        assert w1.proc.terminated is True
        assert w2.bridge_lease.activated_session == "sid_stage_2"
        assert w2.bridge_lease.revoked is False

        # A distinct Pocket phone client can coexist alongside the wall screen (up to cap 2).
        hub._register_codex_session("sid_pocket_1", w_pocket, client_id="pocket_phone9")  # type: ignore[arg-type]
        assert set(hub._codex_sessions) == {"sid_stage_2", "sid_pocket_1"}
        assert w2.bridge_lease.revoked is False
        assert w_pocket.bridge_lease.revoked is False

        # A 3rd distinct client evicts the oldest session.
        hub._register_codex_session("sid_other_3", w3, client_id="display_other7")  # type: ignore[arg-type]
        assert set(hub._codex_sessions) == {"sid_pocket_1", "sid_other_3"}
        assert w2.bridge_lease.revoked is True
        assert w_pocket.bridge_lease.revoked is False
    finally:
        hub.close_all()


def test_start_realtime_webrtc_session_forwards_client_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=tmp_path / "repo",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
    )
    captured: dict[str, Any] = {}

    def _fake_negotiate(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "ok": True,
            "session_id": "rt_cdx_test123",
            "transport": "webrtc",
            "protocol": "codex_v3",
            "backend": "chatgpt_codex_webrtc",
            "model": kwargs["model"],
            "voice": kwargs["voice"],
            "answer_sdp": "v=0\r\n",
        }

    monkeypatch.setattr(service._realtime_hub, "negotiate_openai_or_codex_webrtc", _fake_negotiate)
    res = service.start_realtime_webrtc_session(
        {"offer_sdp": "v=0\r\n", "client_id": "display_shared01", "for_live_call": True}
    )
    assert res["ok"] is True
    assert captured["client_id"] == "display_shared01"


def test_eva_voice_js_shared_client_id_peer_bridge_and_webrtc_negotiation() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed to execute eva-voice.js behavioral checks")
    root = Path(__file__).resolve().parents[3]
    voice_js = (root / "src/eva/adapters/api/dashboard_static/eva-voice.js").read_text(encoding="utf-8")
    harness = r"""
    const assert = require('node:assert/strict');
    const vm = require('node:vm');

    const storageMap = new Map();
    const sharedStorage = {
      getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
      setItem: (k, v) => { storageMap.set(k, String(v)); }
    };

    function makeWindow(origin, parentWin) {
      const listeners = [];
      const posted = [];
      const win = {
        location: { origin },
        sessionStorage: sharedStorage,
        WebSocket: { OPEN: 1 },
        addEventListener: (ev, fn) => { if (ev === 'message') listeners.push(fn); },
        removeEventListener: (ev, fn) => {
          const idx = listeners.indexOf(fn);
          if (idx >= 0) listeners.splice(idx, 1);
        },
        postMessage: (data, targetOrigin) => {
          posted.push({ data, targetOrigin });
        },
        _dispatchMessage: (ev) => { listeners.slice().forEach((fn) => fn(ev)); },
        _posted: posted
      };
      win.window = win;
      win.parent = parentWin || win;
      return win;
    }

    const hostWin = makeWindow('https://eva.local:8766', null);
    const childWin = makeWindow('https://eva.local:8766', hostWin);
    const fetchCalls = [];
    const beaconCalls = [];
    const makeFetch = () => async (url, init) => {
      fetchCalls.push({ url, init });
      return {
        ok: true,
        status: 200,
        json: async () => ({ ok: true, session_id: 'rt_cdx_1', answer_sdp: 'v=0\r\n', protocol: 'codex_v3' })
      };
    };

    const runInWindow = (win) => {
      const ctx = {
        window: win,
        sessionStorage: sharedStorage,
        WebSocket: { OPEN: 1 },
        Blob: class FakeBlob { constructor(parts, opts) { this.parts = parts; this.opts = opts; } },
        navigator: { sendBeacon: (url, blob) => { beaconCalls.push({ url, blob }); return true; } },
        fetch: makeFetch(),
        setTimeout, clearTimeout,
        console
      };
      vm.runInNewContext(VOICE_JS, ctx);
      return win;
    };

    runInWindow(hostWin);
    runInWindow(childWin);

    // 1. Shared display client_id across /wand & 3D Stage; isolated pocket client_id
    const wandId = hostWin.getEvaVoiceClientId('display');
    const stageId = childWin.getEvaVoiceClientId('display');
    const pocketId = childWin.getEvaVoiceClientId('pocket');
    assert.equal(wandId, stageId);
    assert.ok(wandId.startsWith('display_'));
    assert.ok(pocketId.startsWith('pocket_'));
    assert.notEqual(wandId, pocketId);

    // 2. Cross-frame peer bridge: embedded click toggles parent; parent state mirrors to child; untrusted origins rejected
    let hostToggles = 0;
    let hostActive = true;
    const childStates = [];
    const iframeStub = { contentWindow: childWin };
    const hostBridge = hostWin.createEvaVoicePeerBridge({
      embedded: false,
      getIframe: () => iframeStub,
      getState: () => ({ active: hostActive, statusText: '🟢 Live', speakerText: '🎙️ Jaap (89%)', speakerTitle: '' }),
      onToggle: () => { hostToggles += 1; hostActive = !hostActive; hostBridge.pushState(); }
    });
    const childBridge = childWin.createEvaVoicePeerBridge({
      embedded: true,
      onState: (st) => { childStates.push(st); }
    });

    // Child posted initial query -> deliver to host -> deliver host state back to child
    assert.equal(hostWin._posted.length, 1);
    assert.equal(hostWin._posted[0].targetOrigin, 'https://eva.local:8766');
    assert.equal(hostWin._posted[0].data.type, 'query');
    hostWin._dispatchMessage({ origin: 'https://eva.local:8766', source: childWin, data: hostWin._posted[0].data });
    assert.equal(childWin._posted.length, 1);
    childWin._dispatchMessage({ origin: 'https://eva.local:8766', source: hostWin, data: childWin._posted[0].data });
    assert.equal(childStates.length, 1);
    assert.equal(childStates[0].active, true);
    assert.equal(childStates[0].speakerText, '🎙️ Jaap (89%)');

    // Untrusted origin or wrong source must be ignored
    hostWin._dispatchMessage({ origin: 'https://evil.example', source: childWin, data: { channel: 'eva_voice_bridge_v1', type: 'toggle' } });
    hostWin._dispatchMessage({ origin: 'https://eva.local:8766', source: {}, data: { channel: 'eva_voice_bridge_v1', type: 'toggle' } });
    assert.equal(hostToggles, 0);

    // Embedded child requests toggle -> host toggles single session & pushes updated state
    childBridge.requestToggle();
    const toggleMsg = hostWin._posted[hostWin._posted.length - 1];
    assert.equal(toggleMsg.data.type, 'toggle');
    hostWin._dispatchMessage({ origin: 'https://eva.local:8766', source: childWin, data: toggleMsg.data });
    assert.equal(hostToggles, 1);
    childWin._dispatchMessage({ origin: 'https://eva.local:8766', source: hostWin, data: childWin._posted[childWin._posted.length - 1].data });
    assert.equal(childStates[childStates.length - 1].active, false);

    // 3. Shared WebRTC negotiation + stop + speaker note formatting
    const sentDc = [];
    const dc = { readyState: 'open', send: (m) => sentDc.push(JSON.parse(m)) };
    assert.equal(hostWin.evaSendSpeakerContextNote(dc, 'codex_v3', 'Hallo'), true);
    assert.equal(sentDc[0].type, 'session.context.append');
    assert.equal(hostWin.evaSendSpeakerContextNote(dc, 'openai_realtime', 'Hallo 2'), true);
    assert.equal(sentDc[1].type, 'conversation.item.create');

    const fakePc = {
      iceGatheringState: 'complete',
      localDescription: { sdp: 'v=0\r\nfake-offer' },
      createOffer: async () => ({ type: 'offer', sdp: 'v=0\r\nfake-offer' }),
      setLocalDescription: async () => {},
      addEventListener: () => {},
      removeEventListener: () => {}
    };
    (async () => {
      const neg = await hostWin.evaNegotiateWebrtcOffer(fakePc, {
        clientId: wandId,
        forLiveCall: true,
        model: 'gpt-realtime-2.1',
        voice: 'juniper'
      });
      assert.equal(neg.ok, true);
      assert.equal(fetchCalls[0].url, '/internal/v1/appliance/living/realtime/webrtc');
      assert.equal(fetchCalls[0].init.credentials, 'same-origin');
      const body = JSON.parse(fetchCalls[0].init.body);
      assert.equal(body.client_id, wandId);
      assert.equal(body.model, 'gpt-realtime-2.1');
      assert.equal(body.voice, 'juniper');

      hostWin.evaStopRealtimeSession('rt_cdx_1', true);
      assert.equal(beaconCalls.length, 1);
      assert.equal(beaconCalls[0].url, '/internal/v1/appliance/living/realtime/stop');
      assert.equal(fetchCalls[1].init.keepalive, true);
      assert.equal(fetchCalls[1].init.credentials, 'same-origin');
    })().catch((err) => { console.error(err); process.exitCode = 1; });
    """
    script = f"const VOICE_JS = {voice_js!r};\n" + harness
    subprocess.run([node, "-e", script], check=True, timeout=15)


def test_wand_and_3d_stage_both_wire_unified_voice_client_and_bridge() -> None:
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
    from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML

    for html in (WALL_DASHBOARD_HTML, IMMERSIVE_STAGE_HTML):
        assert "getEvaVoiceClientId(" in html
        assert "createEvaVoicePeerBridge(" in html
        assert "createEvaLiveSpeakerMonitor" in html
        assert "evaNegotiateWebrtcOffer(" in html
        assert "evaStopRealtimeSession" in html
        assert "evaSendSpeakerContextNote" in html
        assert "pagehide" in html
    assert "eva_wall_client_id" not in WALL_DASHBOARD_HTML
    assert "eva_stage_client_id" not in IMMERSIVE_STAGE_HTML
    assert "const bioProc = ctx.createScriptProcessor" not in IMMERSIVE_STAGE_HTML

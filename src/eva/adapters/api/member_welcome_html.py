"""Isolated welcome page for a single household invitation."""

MEMBER_WELCOME_HTML = """<!doctype html>
<html lang="nl">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#050914" />
  <title>Welkom bij Eva</title>
  <script type="importmap">
    {
      "imports": {
        "three": "/internal/v1/appliance/stage-assets/three.module.min.js"
      }
    }
  </script>
  <style>
    :root {
      color-scheme: dark;
      --bg: #050914;
      --glass: rgba(12, 22, 44, 0.86);
      --border: rgba(148, 163, 184, 0.22);
      --accent: #38bdf8;
      --emerald: #10b981;
      --text: #f8fafc;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    html, body {
      margin: 0; padding: 0; width: 100vw; height: 100vh; height: 100dvh;
      overflow: hidden; background:
        radial-gradient(circle at 50% 34%, rgba(56, 189, 248, 0.20), transparent 55%),
        radial-gradient(circle at 50% 88%, rgba(16, 185, 129, 0.14), transparent 50%),
        var(--bg);
      color: var(--text);
      font-family: 'Inter', ui-sans-serif, system-ui, -apple-system, sans-serif;
    }
    #eva-canvas {
      position: fixed; inset: 0; width: 100vw; height: 100vh; height: 100dvh; z-index: 1;
    }
    .welcome-dock {
      position: fixed; left: 50%; transform: translateX(-50%);
      bottom: calc(12px + env(safe-area-inset-bottom, 0px));
      z-index: 15; width: min(500px, calc(100vw - 24px));
      padding: 15px 18px; border-radius: 22px;
      background: var(--glass); border: 1px solid var(--border);
      backdrop-filter: blur(20px); -webkit-backdrop-filter: blur(20px);
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.6);
      max-height: min(84dvh, calc(100dvh - 24px)); overflow-y: auto;
    }
    h1 { margin: 0 0 4px; font-size: 1.24rem; }
    .greet { font-size: 0.89rem; line-height: 1.44; color: #e2e8f0; margin-bottom: 10px; }
    .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 9px; }
    .chip {
      padding: 5px 10px; border-radius: 999px; border: 1px solid var(--border);
      background: rgba(15, 23, 42, 0.72); color: #cbd5e1; font-size: 0.77rem; cursor: pointer;
    }
    .chip.selected {
      border-color: var(--emerald); background: rgba(6, 78, 59, 0.65); color: #ecfdf5;
    }
    .wish-in {
      width: 100%; padding: 9px 12px; border-radius: 11px;
      border: 1px solid var(--border); background: rgba(2, 6, 23, 0.72);
      color: var(--text); font-size: 0.88rem; margin-bottom: 8px;
    }
    .row { display: flex; gap: 8px; align-items: center; }
    .btn-main {
      flex: 1; padding: 11px 15px; border-radius: 13px; border: none;
      background: linear-gradient(135deg, #38bdf8, #10b981);
      color: #04121f; font-weight: 700; font-size: 0.91rem; cursor: pointer;
      text-decoration: none; text-align: center; display: inline-block;
    }
    .btn-mic {
      padding: 9px 12px; border-radius: 12px; border: 1px solid rgba(56, 189, 248, 0.45);
      background: rgba(8, 47, 73, 0.65); color: #e0f2fe; font-weight: 600; font-size: 0.82rem; cursor: pointer;
    }
    .btn-mic.rec { border-color: #f43f5e; background: rgba(136, 19, 55, 0.75); color: #fff; }
  </style>
</head>
<body>
  <canvas id="eva-canvas"></canvas>

  <main class="welcome-dock" id="welcome-card">
    <h1 id="wlk-title">Even geduld…</h1>
    <div class="greet" id="wlk-greet">Eva stapt naar voren om je te begroeten…</div>

    <div id="wlk-interactive" hidden>
      <div style="margin-bottom:10px;">
        <button type="button" class="btn-mic" id="btn-hear" style="width:100%; margin-bottom:8px;">
          🔊 Laat Eva je hardop begroeten
        </button>
      </div>
      <div class="chips" id="wlk-chips"></div>
      <input type="text" class="wish-in" id="wlk-wish" placeholder="Of typ wat jij fijn vindt (bijv. humor, rusttijden, hobby's)…" />
      <div class="row" style="margin-bottom:10px;" id="voice-row">
        <button type="button" class="btn-mic" id="btn-wlk-voice" style="width:100%;">
          🎙️ Spreek 3 sec in zodat Eva jouw stem herkent
        </button>
      </div>
      <button type="button" class="btn-main" id="btn-wlk-done" style="width:100%;">
        ✨ Opslaan &amp; Open mijn Eva Pocket
      </button>
    </div>

    <div id="wlk-ready" hidden>
      <a href="#" class="btn-main" id="btn-open-pocket" style="width:100%;">
        🚀 Open mijn persoonlijke Eva Pocket
      </a>
    </div>
  </main>

  <script type="module">
    import * as THREE from 'three';
    import { GLTFLoader } from '/internal/v1/appliance/stage-assets/GLTFLoader.js';

    const $ = id => document.getElementById(id);
    const token = location.pathname.split('/').filter(Boolean).pop() || '';
    let recordedPcmB64 = '';
    let ttsSpeaking = false;

    (function init3D() {
      let renderer;
      try {
        renderer = new THREE.WebGLRenderer({ canvas: $('eva-canvas'), antialias: true, alpha: true });
      } catch (_e) { return; }
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.6));
      const scene = new THREE.Scene();
      const camera = new THREE.PerspectiveCamera(34, window.innerWidth / window.innerHeight, 0.1, 40);
      camera.position.set(0, 1.38, 2.65);
      scene.add(new THREE.HemisphereLight(0xbae6fd, 0x091326, 1.5));
      const key = new THREE.DirectionalLight(0xffffff, 1.85);
      key.position.set(1.5, 2.7, 2.5);
      scene.add(key);
      const rim = new THREE.DirectionalLight(0x10b981, 1.25);
      rim.position.set(-1.8, 2.0, -1.8);
      scene.add(rim);

      let root = null, floorY = 0.04;
      const bones = {}, rest = {}, jawMeshes = [];
      new GLTFLoader().load('/internal/v1/appliance/stage-assets/eva.glb', gltf => {
        root = gltf.scene;
        root.traverse(n => {
          if (n.isBone && n.name) { bones[n.name] = n; rest[n.name] = n.quaternion.clone(); }
          if (n.isSkinnedMesh && n.geometry?.attributes?.position) {
            const pos = n.geometry.attributes.position;
            const jaw = new Float32Array(pos.array.length);
            jaw.set(pos.array);
            for (let i = 0; i < pos.count; i++) {
              const x = pos.getX(i), y = pos.getY(i), z = pos.getZ(i);
              if (z > 0.08 && y >= 1.20 && y <= 1.315) {
                const w = Math.max(0, 1 - Math.abs(x) / 0.14) * Math.sin(Math.PI * Math.max(0, Math.min(1, (y - 1.20) / 0.115)));
                jaw[i * 3 + 1] = y - 0.017 * w;
              }
            }
            n.geometry.morphAttributes.position = [new THREE.BufferAttribute(jaw, 3)];
            n.updateMorphTargets();
            jawMeshes.push(n);
          }
        });
        const box = new THREE.Box3().setFromObject(root);
        root.scale.setScalar(1.68 / Math.max(box.getSize(new THREE.Vector3()).y, 0.01));
        floorY = -new THREE.Box3().setFromObject(root).min.y + 0.04;
        root.position.y = floorY + 0.12;
        scene.add(root);
      });

      const onResize = () => {
        renderer.setSize(window.innerWidth, window.innerHeight, false);
        const aspect = window.innerWidth / Math.max(1, window.innerHeight);
        camera.aspect = aspect;
        camera.position.z = aspect < 0.95 ? Math.min(4.28, 2.75 / Math.max(0.60, aspect * 1.12)) : 2.75;
        camera.position.y = aspect < 0.95 ? 1.29 : 1.36;
        camera.updateProjectionMatrix();
      };
      window.addEventListener('resize', onResize);
      onResize();
      camera.lookAt(0, 1.18, 0);

      const clock = new THREE.Clock();
      const eul = new THREE.Euler(), q = new THREE.Quaternion(), tq = new THREE.Quaternion();
      let waveEnd = performance.now() + 3500;
      function anim() {
        requestAnimationFrame(anim);
        const dt = Math.min(clock.getDelta(), 0.1), t = clock.elapsedTime;
        const open = ttsSpeaking ? Math.max(0.05, Math.abs(Math.sin(t * 12.5)) * 0.72) : 0;
        for (const m of jawMeshes) {
          if (m.morphTargetInfluences?.length) m.morphTargetInfluences[0] = open;
        }
        if (root) {
          const breath = Math.sin(t * 1.6) * 0.5 + 0.5;
          root.position.y = floorY + 0.10 + breath * 0.003;
          const pose = (nm, rx, ry, rz) => {
            if (!bones[nm]) return;
            eul.set(rx, ry, rz, 'XYZ'); q.setFromEuler(eul);
            tq.copy(rest[nm]).multiply(q);
            bones[nm].quaternion.slerp(tq, Math.min(1, dt * 6));
          };
          pose('Head', -0.16 + (ttsSpeaking ? -open * 0.05 : 0), Math.sin(t * 0.6) * 0.05, Math.sin(t * 0.4) * 0.02);
          if (performance.now() < waveEnd) {
            pose('RightArm', -0.55, 0.2, -0.85 + Math.sin(t * 9.0) * 0.2);
          } else {
            pose('RightArm', 0, 0, 0);
          }
        }
        renderer.render(scene, camera);
      }
      anim();
    })();

    let wlkAudioCtx = null, wlkSource = null;
    async function speakNl(text) {
      const clean = String(text || '').trim();
      if (!clean) return;
      try {
        if (wlkSource) { try { wlkSource.stop(); } catch (_e) {} wlkSource = null; }
        const res = await fetch('/internal/v1/appliance/living/speech', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: clean })
        });
        if (res.status === 200) {
          const buf = await res.arrayBuffer();
          if (buf.byteLength > 256) {
            if (!wlkAudioCtx) wlkAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
            if (wlkAudioCtx.state === 'suspended') await wlkAudioCtx.resume();
            const decoded = await wlkAudioCtx.decodeAudioData(buf);
            const src = wlkAudioCtx.createBufferSource();
            src.buffer = decoded;
            src.connect(wlkAudioCtx.destination);
            wlkSource = src;
            ttsSpeaking = true;
            src.onended = () => { ttsSpeaking = false; wlkSource = null; };
            src.start(0);
            return;
          }
        }
      } catch (_e) {}
    }

    async function record3sVoice() {
      const btn = $('btn-wlk-voice');
      btn.disabled = true;
      btn.classList.add('rec');
      btn.textContent = '🎙️ Zeg nu rustig: "Hoi Eva, ik ben het!" (3 sec)…';
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const src = ctx.createMediaStreamSource(stream);
        const proc = ctx.createScriptProcessor(4096, 1, 1);
        const chunks = [];
        let total = 0;
        const rate = ctx.sampleRate || 48000;
        proc.onaudioprocess = ev => {
          if (total >= 48000) return;
          const inp = ev.inputBuffer.getChannelData(0);
          const ratio = rate / 16000;
          const n = Math.floor(inp.length / ratio);
          const arr = new Int16Array(n);
          for (let i = 0; i < n; i++) {
            const s = Math.max(-1, Math.min(1, inp[Math.floor(i * ratio)]));
            arr[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
          }
          chunks.push(arr);
          total += n;
        };
        src.connect(proc);
        proc.connect(ctx.destination);
        await new Promise(r => setTimeout(r, 3100));
        proc.disconnect();
        await ctx.close();
        stream.getTracks().forEach(t => t.stop());

        const merged = new Int16Array(total);
        let off = 0;
        for (const c of chunks) { merged.set(c, off); off += c.length; }
        const bytes = new Uint8Array(merged.buffer);
        let bin = '';
        for (let i = 0; i < bytes.length; i += 0x8000) {
          bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
        }
        recordedPcmB64 = btoa(bin);
        btn.classList.remove('rec');
        btn.textContent = '✓ Stemgeluid vastgelegd (100% lokaal in huis)';
      } catch (_e) {
        btn.classList.remove('rec');
        btn.disabled = false;
        btn.textContent = '⚠️ Microfoon niet beschikbaar (je kunt gewoon doorgaan)';
      }
    }

    async function initWelcome() {
      const res = await fetch(`/internal/v1/appliance/welcome/${encodeURIComponent(token)}`);
      const d = await res.json();
      if (!res.ok) {
        $('wlk-title').textContent = 'Uitnodiging niet geldig';
        $('wlk-greet').textContent = d.detail || 'Vraag in huis even om een verse QR-code.';
        return;
      }
      $('wlk-title').textContent = `Hoi ${d.member_name}! 👋`;
      $('wlk-greet').textContent = d.greeting_text;
      $('wlk-interactive').hidden = false;
      if (d.role !== 'gezin') $('voice-row').style.display = 'none';

      const chipsEl = $('wlk-chips');
      (d.wish_chips || []).forEach(txt => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'chip';
        b.textContent = txt;
        b.onclick = () => {
          b.classList.toggle('selected');
          const picked = [...chipsEl.querySelectorAll('.chip.selected')].map(x => x.textContent);
          $('wlk-wish').value = picked.join('; ');
        };
        chipsEl.appendChild(b);
      });

      $('btn-hear').onclick = () => speakNl(d.greeting_text);
      $('btn-wlk-voice').onclick = record3sVoice;

      $('btn-wlk-done').onclick = async () => {
        const btn = $('btn-wlk-done');
        btn.disabled = true;
        btn.textContent = 'Je eigen Eva Pocket klaarmaken…';
        try {
          const r = await fetch(`/internal/v1/appliance/welcome/${encodeURIComponent(token)}/complete`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              wishes: $('wlk-wish').value.trim(),
              audio_pcm_b64: recordedPcmB64
            })
          });
          const out = await r.json();
          if (!r.ok) {
            $('wlk-greet').textContent = out.detail || 'Er ging iets mis.';
            btn.disabled = false;
            return;
          }
          $('wlk-greet').textContent = out.reply_text;
          speakNl(out.reply_text);
          $('wlk-interactive').hidden = true;
          $('wlk-ready').hidden = false;
          $('btn-open-pocket').href = out.pocket_path || out.pocket_url;
        } catch (_e) {
          btn.disabled = false;
          btn.textContent = '✨ Opslaan & Open mijn Eva Pocket';
        }
      };
    }

    initWelcome();
  </script>
</body>
</html>
"""

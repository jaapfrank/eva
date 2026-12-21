"""User-friendly, LAN/loopback-gated wizard API & UI for Eva's character, modules, and appliance setup."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
from pathlib import Path
from stat import S_ISREG
from typing import Any, Mapping

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)

from eva.data_paths import runtime_data_dir
from eva.adapters.api.appliance_recovery import recovery_html, requests_html_document
from eva.adapters.api.dashboard_work import is_private_work_path
from eva.adapters.api.runtime_source import install_runtime_source_route
from eva.adapters.api.immersive_stage_html import (
    IMMERSIVE_STAGE_HTML,
    MEMBER_WELCOME_HTML,
)
from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML
from eva.adapters.api.wall_wake import install_wall_wake, notice_local_wake
from eva.application.appliance_setup import DASHBOARD_DOCUMENT_PATHS, ApplianceSetupPort
from eva.application.pocket_browser import PocketBrowserPort, PocketBrowserRejected


_SESSION_COOKIE = "eva_appliance_session"
_WELCOME_COOKIE = "eva_welcome_stage"
_CORTEX_STATIC_DIR = Path(__file__).resolve().parent / "cortex_static"
_DASHBOARD_STATIC_DIR = Path(__file__).resolve().parent / "dashboard_static"
_ALLOWED_DASHBOARD_STATIC = {
    "eva-voice.js", "eva-wall-live.js", "vad-worklet.js", "eva-wall-overlay.js", "eva-wall-view.js",
    "eva-wake-local.js", "eva-wake-local.wasm", "eva-wake-local.bin",
}
_STAGE_ASSETS: dict[str, str] = {
    "eva.glb": "model/gltf-binary",
    "three.module.min.js": "application/javascript",
    "three.core.min.js": "application/javascript",
    "GLTFLoader.js": "application/javascript",
    "BufferGeometryUtils.js": "application/javascript",
}
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; connect-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_STAGE_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' data: blob:; frame-src 'self' blob: data:; "
        "connect-src 'self' ws: wss: data: blob:; "
        "worker-src 'self' blob:; base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

_POCKET_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs>
    <radialGradient id="evaG" cx="38%" cy="32%" r="68%">
      <stop offset="0%" stop-color="#38bdf8"/>
      <stop offset="55%" stop-color="#0ea5e9"/>
      <stop offset="100%" stop-color="#0f172a"/>
    </radialGradient>
  </defs>
  <rect width="512" height="512" rx="112" fill="#050914"/>
  <circle cx="256" cy="256" r="168" fill="url(#evaG)"/>
  <circle cx="212" cy="216" r="46" fill="#e0f2fe" fill-opacity="0.35"/>
  <text x="256" y="294" text-anchor="middle" font-family="system-ui,-apple-system,sans-serif" font-size="140" font-weight="800" fill="#f8fafc">E</text>
</svg>
"""

_POCKET_SW_JS = """/* Eva Pocket Service Worker — Offline Shell & RFC 8291/8292 Web Push */
self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
  let data = { title: 'Eva Pocket', body: 'Eva heeft een bericht voor je.', url: '/?pocket=1', tag: 'eva-pocket' };
  try {
    if (event.data) {
      const parsed = event.data.json();
      if (parsed && typeof parsed === 'object') {
        data = Object.assign(data, parsed);
      }
    }
  } catch (_e) {
    try {
      const txt = event.data ? event.data.text() : '';
      if (txt) data.body = txt;
    } catch (_e2) {}
  }
  event.waitUntil(
    self.registration.showNotification(data.title || 'Eva Pocket', {
      body: data.body || '',
      icon: '/internal/v1/appliance/pocket-icon.svg',
      badge: '/internal/v1/appliance/pocket-icon.svg',
      tag: data.tag || 'eva-pocket',
      renotify: true,
      data: { url: data.url || '/?pocket=1' }
    })
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = (event.notification && event.notification.data && event.notification.data.url) || '/?pocket=1';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if ('focus' in client) {
          client.focus();
          if ('navigate' in client && targetUrl) {
            try { client.navigate(targetUrl); } catch (_e) {}
          }
          return;
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});
"""

_PAIR_HTML = """<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Eva · Koppelen</title>
<style>
  :root{color-scheme:dark;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  body{margin:0;min-height:100vh;display:grid;place-items:center;background:#07111c;color:#edf6ff;padding:1.5rem}
  main{max-width:460px;width:100%;background:#102337;border:1px solid #2b4a66;border-radius:20px;padding:2rem;box-shadow:0 24px 60px rgba(0,0,0,.45)}
  .badge{display:inline-block;padding:.25rem .65rem;border-radius:999px;background:#163854;color:#8ad0ff;font-size:.8rem;font-weight:600;margin-bottom:.75rem}
  h1{margin:.2rem 0 .6rem;font-size:1.55rem}
  p{color:#b7cde0;line-height:1.5}
  label{display:block;margin-top:1.25rem;font-weight:600;font-size:.92rem}
  input{box-sizing:border-box;width:100%;margin-top:.45rem;padding:.78rem .95rem;border-radius:10px;border:1px solid #486b8a;background:#081523;color:#fff;font-size:1rem;letter-spacing:.04em}
  button{width:100%;margin-top:1rem;padding:.82rem 1rem;border:0;border-radius:10px;background:#2ea877;color:#041b12;font-weight:700;font-size:1rem;cursor:pointer}
  button:hover{background:#3bc08a}
  #pair-msg{margin-top:.9rem;min-height:1.3rem;color:#ffca78;font-size:.92rem}
</style>
</head>
<body>
<main>
  <span class="badge">EVA · INSTALLER &amp; BEHEER</span>
  <h1>Koppel met je Eva-installatie</h1>
  <p>Alleen apparaten op jouw eigen thuisnetwerk mogen verbinden. Typ de korte 6-teken schermcode (bijv. <strong>K7M-4P9</strong>) of gebruik je eenmalige koppelcode.</p>
  <form id="pair-form">
    <label for="pair-code">Schermcode (6 tekens) of Koppelcode</label>
    <input id="pair-code" autocomplete="off" spellcheck="false" placeholder="K7M-4P9  of  EVA-XXXX-XXXX-XXXX" required>
    <button type="submit">Koppel dit scherm / apparaat</button>
  </form>
  <button id="pair-local-btn" type="button" hidden style="margin-top:.65rem;background:#1d4ed8;color:#eff6ff">Direct openen op deze pc</button>
  <p id="pair-msg" role="status"></p>
</main>
<script>
(() => {
  const msg = document.getElementById('pair-msg');
  const input = document.getElementById('pair-code');
  const form = document.getElementById('pair-form');
  const localBtn = document.getElementById('pair-local-btn');
  async function tryLocalLoopbackPair() {
    msg.textContent = 'Lokale pc herkend — Eva direct openen…';
    const res = await fetch('/internal/v1/appliance/pair-local', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'},
      body: '{}'
    });
    if (res.ok) {
      location.replace('/');
      return true;
    }
    return false;
  }
  async function submitCode(code) {
    msg.textContent = 'Koppelcode controleren…';
    const compact = String(code || '').replace(/[^A-Za-z0-9]/g, '');
    if (compact.length === 6) {
      const shortRes = await fetch('/internal/v1/appliance/koppel-code', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({code})
      });
      if (shortRes.ok) {
        const shortData = await shortRes.json().catch(() => ({}));
        location.replace(shortData.redirect_path || '/');
        return;
      }
      let shortDetail = 'Schermcode verlopen of ongeldig.';
      try { const d = await shortRes.json(); if (d.detail) shortDetail = d.detail; } catch {}
      msg.textContent = shortDetail;
      return;
    }
    const res = await fetch('/internal/v1/appliance/pair', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({code})
    });
    if (res.ok) {
      const sp = new URLSearchParams(location.search);
      const goKiosk = sp.get('kiosk') === '1' || String(code).startsWith('EVA-DISP-');
      const goPocket = sp.get('pocket') === '1' || String(code).startsWith('EVA-PKT-');
      location.replace(goKiosk ? '/?kiosk=1' : (goPocket ? '/?pocket=1' : '/'));
      return;
    }
    let detail = 'Koppelcode geweigerd.';
    try { const data = await res.json(); if (data.detail) detail = data.detail; } catch {}
    msg.textContent = detail;
  }
  const hashCode = decodeURIComponent(location.hash.slice(1)).trim();
  const isLoopbackHost = location.hostname === '127.0.0.1' || location.hostname === 'localhost' || location.hostname === '[::1]';
  if (isLoopbackHost) {
    localBtn.hidden = false;
    localBtn.addEventListener('click', () => { tryLocalLoopbackPair().catch(() => {}); });
  }
  if (hashCode) {
    history.replaceState(null, '', location.pathname + location.search);
    input.value = hashCode;
    submitCode(hashCode).catch(() => { msg.textContent = 'Verbinding met Eva mislukt.'; });
  } else if (isLoopbackHost && location.pathname !== '/koppel') {
    tryLocalLoopbackPair().catch(() => { msg.textContent = 'Klik op "Direct openen op deze pc" of vul je koppelcode in.'; });
  }
  form.addEventListener('submit', (ev) => {
    ev.preventDefault();
    submitCode(input.value.trim()).catch(() => { msg.textContent = 'Verbinding met Eva mislukt.'; });
  });
})();
</script>
</body>
</html>"""


_APP_HTML = """<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Eva · Instellen &amp; Beheren</title>
<style>
  :root{color-scheme:dark;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;--bg:#07111c;--card:#0f2033;--card2:#142a42;--border:#2b4a66;--text:#edf6ff;--muted:#9fb9d0;--accent:#36be86;--accentText:#042014;--warn:#ffca78;--err:#ff8e8e}
  *{box-sizing:border-box}
  body{margin:0;background:radial-gradient(circle at top right,#102b46,var(--bg) 55%);color:var(--text);min-height:100vh}
  header{border-bottom:1px solid var(--border);background:rgba(9,20,34,.92);backdrop-filter:blur(8px);position:sticky;top:0;z-index:10}
  .topbar{max-width:1040px;margin:0 auto;padding:.9rem 1.25rem;display:flex;flex-wrap:wrap;gap:.8rem;align-items:center;justify-content:space-between}
  .brand{display:flex;align-items:center;gap:.65rem;font-weight:700;font-size:1.1rem}
  .dot{width:11px;height:11px;border-radius:50%;background:var(--warn)}
  .dot.ok{background:var(--accent);box-shadow:0 0 12px var(--accent)}
  .pills{display:flex;flex-wrap:wrap;gap:.45rem;align-items:center}
  .pill{font-size:.82rem;padding:.3rem .65rem;border-radius:999px;background:#16314c;border:1px solid var(--border);color:var(--muted)}
  .pill.ok{color:#9ff7cf;border-color:#2c7a5b;background:#0e3326}
  .btn-link{display:inline-flex;align-items:center;gap:.35rem;text-decoration:none;font-size:.84rem;font-weight:700;padding:.4rem .8rem;border-radius:9px;background:var(--accent);color:var(--accentText)}
  .btn-link.alt{background:#183754;color:#edf6ff;border:1px solid #3c6790}
  main{max-width:1080px;margin:0 auto;padding:1.4rem 1.25rem 3rem}
  .tabs{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:.5rem;margin-bottom:1.35rem}
  @media(max-width:920px){.tabs{grid-template-columns:repeat(3,1fr)}}
  @media(max-width:580px){.tabs{grid-template-columns:repeat(2,1fr)}}
  .tab{padding:.75rem .7rem;border-radius:12px;border:1px solid var(--border);background:var(--card);color:var(--muted);font-weight:600;font-size:.9rem;cursor:pointer;text-align:left}
  .tab.active{background:#183754;border-color:#5ea8e6;color:#fff}
  .tab small{display:block;font-weight:400;font-size:.76rem;color:var(--muted);margin-top:.15rem}
  .panel{display:none;background:var(--card);border:1px solid var(--border);border-radius:18px;padding:1.5rem}
  .panel.active{display:block}
  h2{margin:0 0 .35rem;font-size:1.35rem}
  .lead{margin:0 0 1.2rem;color:var(--muted);line-height:1.5}
  .grid2{display:grid;grid-template-columns:1fr 1fr;gap:1.1rem}
  @media(max-width:780px){.grid2{grid-template-columns:1fr}}
  .field{margin-bottom:.95rem}
  .field label{display:block;font-weight:600;font-size:.9rem;margin-bottom:.35rem}
  .field input,.field select,.field textarea{width:100%;padding:.68rem .82rem;border-radius:10px;border:1px solid #3c5f80;background:#081523;color:#fff;font:inherit}
  .field textarea{min-height:84px;resize:vertical}
  .presets{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.7rem;margin-bottom:1.1rem}
  @media(max-width:650px){.presets{grid-template-columns:1fr}}
  .preset{padding:.85rem;border-radius:12px;border:1px solid var(--border);background:var(--card2);cursor:pointer;text-align:left;color:var(--text)}
  .preset.selected{border-color:var(--accent);background:#10322b}
  .preset strong{display:block;margin-bottom:.25rem}
  .preset span{font-size:.84rem;color:var(--muted);line-height:1.35;display:block}
  .preview-box{background:#091726;border:1px solid #2e5273;border-radius:14px;padding:1.1rem;height:100%}
  .bubble{padding:.75rem .95rem;border-radius:12px;margin:.55rem 0;line-height:1.45;font-size:.93rem}
  .bubble.user{background:#193552;margin-left:1.5rem}
  .bubble.eva{background:#12372c;border:1px solid #266c55;margin-right:1.5rem}
  .module-card{border:1px solid var(--border);background:var(--card2);border-radius:14px;padding:1rem 1.1rem;margin-bottom:.85rem}
  .module-head{display:flex;justify-content:space-between;align-items:flex-start;gap:1rem}
  .switch-wrap{display:flex;align-items:center;gap:.5rem;font-weight:600;white-space:nowrap}
  .module-body{margin-top:.9rem;padding-top:.9rem;border-top:1px solid #294661;display:none}
  .module-card.enabled .module-body{display:block}
  .btn-row{display:flex;flex-wrap:wrap;gap:.65rem;margin-top:1.1rem;align-items:center}
  button.primary{padding:.72rem 1.2rem;border:0;border-radius:10px;background:var(--accent);color:var(--accentText);font-weight:700;font-size:.95rem;cursor:pointer}
  button.secondary{padding:.68rem 1rem;border:1px solid #4d7599;border-radius:10px;background:#132a42;color:#edf6ff;font-weight:600;font-size:.9rem;cursor:pointer}
  button:disabled{opacity:.45;cursor:not-allowed}
  .status-msg{font-size:.9rem;color:#9ff7cf;min-height:1.2rem;margin-top:.55rem}
  .status-msg.err{color:var(--err)}
  .device-box{background:#091726;border:1px dashed #4da5e8;border-radius:12px;padding:.95rem;margin-top:.75rem}
  .code-big{font:700 1.4rem ui-monospace,monospace;letter-spacing:.12em;color:#8de8ff;margin:.35rem 0}
  .step-list{list-style:none;padding:0;margin:.8rem 0}
  .step-list li{padding:.5rem .7rem;border-radius:8px;background:#0a1929;margin-bottom:.4rem;border:1px solid #233f59;font-size:.9rem}
  .muted{color:var(--muted);font-size:.88rem}
  .qr-box{display:grid;grid-template-columns:196px 1fr;gap:1.1rem;align-items:center;margin-top:.85rem;padding:1rem;border-radius:14px;background:#081625;border:1px solid #2f5578}
  @media(max-width:680px){.qr-box{grid-template-columns:1fr;justify-items:center}}
  .qr-box img{width:184px;height:184px;border-radius:10px;background:#fff;padding:6px;display:block}
  .chip-row{display:flex;flex-wrap:wrap;gap:.45rem;margin:.55rem 0}
  .chip{border:1px solid #355b7d;background:#112941;color:#d6ebff;border-radius:999px;padding:.35rem .75rem;font-size:.84rem;cursor:pointer}
  .chip:hover{border-color:#69b8f7;background:#183a5b}
  .chat-live{background:#071320;border:1px solid #264663;border-radius:14px;padding:1rem;min-height:110px;margin:.7rem 0;white-space:pre-wrap;line-height:1.5}
  .grant-list{list-style:none;padding:0;margin:.75rem 0 0}
  .grant-list li{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:.5rem;padding:.55rem .75rem;border-radius:9px;background:#0a1929;border:1px solid #223e58;margin-bottom:.4rem;font-size:.9rem}
  details{margin-top:.9rem;border:1px solid #26435e;border-radius:10px;padding:.65rem .85rem;background:#0b1a2b}
  summary{cursor:pointer;font-weight:600;color:#b7d5ef}
</style>
</head>
<body>
<header>
  <div class="topbar">
    <div class="brand"><span id="hdr-dot" class="dot"></span><span>Eva Setup, Karakter &amp; Contact</span></div>
    <div class="pills">
      <span id="pill-db" class="pill">Database: …</span>
      <span id="pill-mem" class="pill">Geheugen: …</span>
      <span id="pill-model" class="pill">AI-Model: …</span>
      <span id="pill-tg" class="pill" hidden>Telegram: gekoppeld</span>
      <a class="btn-link" href="/">✨ Open 3D Podium</a>
      <a id="open-chat" class="btn-link alt" href="/internal/v1/dashboard/conversation" target="_blank" rel="noopener" hidden>Praat met Eva</a>
      <a id="open-stage" class="btn-link alt" href="/" hidden style="display:none">3D Podium</a>
      <a id="open-dash" class="btn-link alt" href="/internal/v1/dashboard" target="_blank" rel="noopener" hidden>Dashboard</a>
    </div>
  </div>
</header>

<main>
  <nav class="tabs" aria-label="Stappen">
    <button class="tab active" data-tab="0">1. Jij &amp; Hardware<small>Gezin &amp; pc</small></button>
    <button class="tab" data-tab="1">2. Eva's Karakter<small>Toon &amp; humor</small></button>
    <button class="tab" data-tab="2">3. AI-Brein<small>15+ modellen</small></button>
    <button class="tab" data-tab="3">4. Modules<small>Huis, Spraak, Mail…</small></button>
    <button class="tab" data-tab="4">5. Activeren<small>Opslaan &amp; back-up</small></button>
    <button class="tab" data-tab="5">6. Contact &amp; Telefoon<small>QR, Telegram &amp; test</small></button>
  </nav>

  <!-- TAB 1: Jij & Hardware -->
  <section class="panel active" data-panel="0">
    <div class="module-card enabled" style="margin-bottom:1.1rem">
      <div class="module-head">
        <div>
          <strong>🌍 Welkom! Kies direct jullie taal / Choose your language</strong>
          <div class="muted">UI, spraakherkenning en Eva's vaste stem schakelen direct mee.</div>
        </div>
        <span id="welcome-lang-badge" class="pill ok">nl-NL</span>
      </div>
      <div id="welcome-lang-pills" class="chip-row" style="margin-top:.65rem">
        <button class="chip lang-quick-pill" type="button" data-lang="nl-NL">🇳🇱 Nederlands</button>
        <button class="chip lang-quick-pill" type="button" data-lang="en-US">🇺🇸 English</button>
        <button class="chip lang-quick-pill" type="button" data-lang="de-DE">🇩🇪 Deutsch</button>
        <button class="chip lang-quick-pill" type="button" data-lang="fr-FR">🇫🇷 Français</button>
        <button class="chip lang-quick-pill" type="button" data-lang="es-ES">🇪🇸 Español</button>
      </div>
    </div>
    <h2 id="step1-heading">1. Wie woont hier &amp; wat voor pc is dit?</h2>
    <p class="lead">Eva stemt hiermee haar aanspreking en geheugengebruik automatisch af op jouw hardware.</p>
    <div class="grid2">
      <div>
        <div class="field"><label for="owner-name">Jouw naam</label><input id="owner-name" maxlength="80" placeholder="Jaap"></div>
        <div class="field"><label for="family-members">Gezinsleden (optioneel, komma-gescheiden)</label><input id="family-members" placeholder="bijv. Lola"></div>
        <div class="field"><label for="install-name">Naam van deze plek</label><input id="install-name" maxlength="80" value="Eva thuis"></div>
        <div class="grid2">
          <div class="field">
            <label for="profile-lang">Taal / Language</label>
            <select id="profile-lang">
              <option value="nl-NL">Nederlands (Nederland)</option>
              <option value="en-US">English (United States)</option>
              <option value="en-GB">English (United Kingdom)</option>
              <option value="de-DE">Deutsch (Deutschland)</option>
              <option value="fr-FR">Français (France)</option>
              <option value="es-ES">Español (España)</option>
            </select>
          </div>
          <div class="field"><label for="profile-tz">Tijdzone</label><input id="profile-tz" value="Europe/Amsterdam"></div>
        </div>
      </div>
      <div>
        <div class="field">
          <label>Gedetecteerde hardware</label>
          <p id="hw-detected" class="muted">Laden…</p>
        </div>
        <div class="field">
          <label for="hw-tier">Prestatieprofiel</label>
          <select id="hw-tier"></select>
        </div>
        <p id="hw-tier-desc" class="muted"></p>
      </div>
    </div>
    <div class="btn-row">
      <button id="save-profile" class="primary" type="button">Bewaar &amp; naar Karakter →</button>
      <span id="msg-profile" class="status-msg"></span>
    </div>
  </section>

  <!-- TAB 2: Eva's Karakter -->
  <section class="panel" data-panel="1">
    <h2>2. Eva's karakter samenstellen</h2>
    <p class="lead">Kies een basiskarakter en schaaf haar naam, toon en initiatief bij. Elke opslag wordt cryptografisch ondertekend (met 1-klik terugzetten naar de vorige versie).</p>
    <div id="char-presets" class="presets"></div>
    <div class="grid2">
      <div>
        <div class="grid2">
          <div class="field"><label for="char-name">Naam</label><input id="char-name" maxlength="64" value="Eva"></div>
          <div class="field"><label for="char-pronouns">Voornaamwoorden</label><input id="char-pronouns" value="zij, haar"></div>
        </div>
        <div class="field"><label for="char-temp">Karaker-eigenschappen (komma-gescheiden)</label><input id="char-temp"></div>
        <div class="field"><label for="char-humour">Humor</label><input id="char-humour"></div>
        <div class="field"><label for="char-voice">Spreekstijl</label><input id="char-voice"></div>
        <div class="field">
          <label for="char-proactivity">Eigen initiatief</label>
          <select id="char-proactivity">
            <option value="quiet">Rustig · wacht tot je iets vraagt</option>
            <option value="balanced">Gebalanceerd · denkt mee bij duidelijke aanleiding</option>
            <option value="proactive">Ondernemend · geeft uit zichzelf seintjes en suggesties</option>
          </select>
        </div>
        <div class="field"><label for="char-rules">Extra huisafspraken (optioneel)</label><textarea id="char-rules" placeholder="Bijv. houd berichten op werkdagen kort; spreek buiten werktijd informeel."></textarea></div>
      </div>
      <div>
        <div class="preview-box">
          <strong>Live voorbeeldgesprek</strong>
          <p class="muted" style="margin:.2rem 0 .8rem">Zo klinkt jouw huidige keuze in de praktijk:</p>
          <div id="prev-user" class="bubble user"></div>
          <div id="prev-eva" class="bubble eva"></div>
          <p id="prev-init" class="muted"></p>
          <p id="char-version" class="muted"></p>
        </div>
        <details>
          <summary>Geavanceerd: SOUL.md importeren of downloaden</summary>
          <div class="field" style="margin-top:.7rem"><label for="soul-raw">Plak een bestaande SOUL.md (laat leeg om bovenstaande velden te gebruiken)</label><textarea id="soul-raw" placeholder="# Eva&#10;&#10;## Temperament&#10;warm, attent"></textarea></div>
          <a class="secondary" style="display:inline-block;text-decoration:none;padding:.45rem .8rem;border-radius:8px" href="/internal/v1/appliance/character/soul-export" download="SOUL.md">Download huidige SOUL.md</a>
        </details>
      </div>
    </div>
    <div class="btn-row">
      <button id="save-char" class="primary" type="button">Karakter opslaan &amp; naar AI-Brein →</button>
      <button id="rollback-char" class="secondary" type="button" disabled>Vorige karakter terugzetten</button>
      <span id="msg-char" class="status-msg"></span>
    </div>
  </section>

  <!-- TAB 3: AI-Brein -->
  <section class="panel" data-panel="2">
    <h2>3. AI-Brein &amp; Kostenplafond</h2>
    <p class="lead">Koppel Eva en haar geheugen aan ChatGPT (Codex-abonnement) of een eigen API-sleutel.</p>
    <div class="grid2">
      <div class="module-card">
        <strong>Optie A · ChatGPT / OpenAI Codex-abonnement (aanbevolen)</strong>
        <p class="muted">Gebruikt jouw bestaande abonnement voor zowel Eva als Hindsight. Geen losse API-kosten.</p>
        <p id="codex-state" class="status-msg"></p>
        <div class="btn-row">
          <button id="codex-start" class="primary" type="button">Inloggen met ChatGPT</button>
        </div>
        <div id="codex-device" class="device-box" hidden>
          <p style="margin:0">1. Open onderstaande link in je browser:</p>
          <p style="margin:.35rem 0"><a id="codex-url" href="#" target="_blank" rel="noopener" style="color:#8de8ff;font-weight:700"></a></p>
          <p style="margin:.4rem 0 0">2. Vul deze code in:</p>
          <div id="codex-code" class="code-big"></div>
          <p class="muted" style="margin:0">Deze pagina merkt automatisch zodra het inloggen klaar is.</p>
        </div>
      </div>

      <div class="module-card">
        <strong>Optie B · 14 Cloud- &amp; Lokale Modellen (Gemini, Claude, OpenRouter, Ollama…)</strong>
        <p id="api-hint" class="muted">Handig als extra model of als je zonder ChatGPT-abonnement wilt draaien.</p>
        <div class="field" style="margin-top:.7rem"><label for="api-preset">Provider</label><select id="api-preset"></select></div>
        <div class="grid2">
          <div class="field"><label for="api-model">Model</label><input id="api-model"></div>
          <div class="field"><label for="api-endpoint">Endpoint</label><input id="api-endpoint"></div>
        </div>
        <div id="api-key-wrap" class="field"><label for="api-key">API-sleutel</label><input id="api-key" type="password" autocomplete="new-password" placeholder="Plak API-sleutel"></div>
        <button id="api-save" class="secondary" type="button">Test &amp; sla model op</button>
        <p id="msg-api" class="status-msg"></p>
      </div>
    </div>

    <div class="module-card" style="margin-top:1rem">
      <div class="grid2">
        <div class="field"><label for="spend-cap">Maandelijks plafond voor losse API-uitgaven (€)</label><input id="spend-cap" type="number" min="0" max="10000" step="1" value="0"></div>
        <div class="field"><label for="reasoning-effort">Denkdiepte</label>
          <select id="reasoning-effort">
            <option value="low">Snel (low)</option>
            <option value="medium">Gebalanceerd (medium)</option>
            <option value="high">Diep nadenken (high)</option>
          </select>
        </div>
      </div>
      <div class="btn-row">
        <button id="save-budget" class="primary" type="button">Bewaar AI-instelling &amp; naar Modules →</button>
        <span id="msg-budget" class="status-msg"></span>
      </div>
    </div>
  </section>

  <!-- TAB 4: Modules -->
  <section class="panel" data-panel="3">
    <h2>4. Modules &amp; Koppelingen</h2>
    <p class="lead">Zet alleen aan wat je wilt gebruiken. Je kunt later altijd terugkomen om extra modules toe te voegen.</p>
    <div class="module-card enabled">
      <div class="module-head">
        <div><strong>Altijd aan · Webdashboard &amp; Gelaagd Geheugen (PostgreSQL + Hindsight)</strong><div class="muted">De basis voor gesprekken, afspraken, geheugen en het eigenaardashboard.</div></div>
        <span class="pill ok">Inbegrepen</span>
      </div>
    </div>
    <div id="modules-container"></div>
    <div class="module-card enabled" style="margin-top:1rem">
      <strong>🔐 Wachtwoordkluis Importeren (Bitwarden / Vaultwarden / 1Password / LastPass)</strong>
      <p class="muted" style="margin:.35rem 0 .7rem">Verwerkt je <code>.json</code> of <code>.csv</code> export 100% lokaal buiten het AI-model om en versleutelt gekozen thuisdiensten met AES-256 in Eva's Kluis.</p>
      <div class="btn-row" style="margin-top:.4rem">
        <label class="secondary" style="padding:.62rem .95rem;border-radius:10px;border:1px solid #4d7599;cursor:pointer">Kies kluis-export (.json / .csv)<input id="vault-imp-file" type="file" accept=".json,.csv,.1pux,application/json,text/csv" hidden></label>
        <button id="vault-imp-all-btn" class="primary" type="button" hidden>Importeer geselecteerde items in Kluis</button>
        <span id="msg-vault-imp" class="status-msg"></span>
      </div>
      <ul id="vault-imp-list" class="grant-list"></ul>
    </div>
    <div class="btn-row">
      <button id="to-apply" class="primary" type="button">Naar Overzicht &amp; Installeren →</button>
    </div>
  </section>

  <!-- TAB 5: Installeren & Beheer -->
  <section class="panel" data-panel="4">
    <h2>5. Overzicht, Activeren &amp; Profiel Overzetten</h2>
    <p class="lead">Controleer je keuzes. Klik op <strong>Eva opslaan &amp; activeren</strong> om alles actief te maken en ga daarna direct naar <strong>6. Contact &amp; Telefoon</strong>.</p>
    <div id="summary-box" class="module-card"></div>
    <div class="btn-row">
      <button id="apply-btn" class="primary" type="button">Eva opslaan &amp; activeren</button>
      <button id="to-contact-btn" class="secondary" type="button">Naar 6. Contact &amp; Telefoon →</button>
      <a class="secondary" style="text-decoration:none;padding:.72rem 1rem;border-radius:10px;border:1px solid var(--border);color:var(--text)" href="/internal/v1/appliance/export" download="eva-appliance-profiel.json">Exporteer profiel (.json)</a>
      <label class="secondary" style="padding:.72rem 1rem;border-radius:10px;border:1px solid var(--border);cursor:pointer">Importeer profiel (.json)<input id="import-file" type="file" accept=".json,application/json" hidden></label>
      <span id="msg-apply" class="status-msg"></span>
    </div>
    <ul id="apply-steps" class="step-list"></ul>
  </section>

  <!-- TAB 6: Contact & Telefoon (QR, Telegram & Live Gesprekstest) -->
  <section class="panel" data-panel="5">
    <h2>6. Contact maken met Eva — Telefoon, Telegram &amp; Live Test</h2>
    <p class="lead">Geen gedoe met gebruikers-ID's of poorten: test hier meteen het gesprek met Eva en koppel je telefoon of gezinsleden in één QR-scan.</p>

    <!-- 6A: Directe Live Gesprekstest -->
    <div class="module-card enabled" style="margin-bottom:1.1rem">
      <strong>A · Zeg meteen gedag tegen Eva (Live Contacttest)</strong>
      <p class="muted" style="margin:.25rem 0 .5rem">Stuurt een écht bericht via Eva's levende kern en toont haar antwoord direct terwijl ze schrijft.</p>
      <div class="chip-row">
        <button class="chip quick-prompt" type="button" data-prompt="Hoi Eva! Stel jezelf kort voor en vertel voor wie je hier in huis klaarstaat.">Hoi Eva! Stel jezelf voor</button>
        <button class="chip quick-prompt" type="button" data-prompt="Zet volkorenpasta, verse basilicum en parmezaan op de boodschappenlijst.">Test boodschappenlijst</button>
        <button class="chip quick-prompt" type="button" data-prompt="Hoe kunnen wij hier in huis het fijnst met jou samenwerken?">Hoe werken we fijn samen?</button>
      </div>
      <div class="grid2" style="grid-template-columns:1fr auto;align-items:end">
        <div class="field" style="margin:0"><label for="live-chat-in">Jouw bericht aan Eva</label><input id="live-chat-in" placeholder="Typ een bericht aan Eva…"></div>
        <button id="live-chat-send" class="primary" type="button">Verstuur live</button>
      </div>
      <div id="live-chat-out" class="chat-live muted">Klik op een voorbeeldzin of typ zelf een bericht om direct contact met Eva te testen.</div>
      <div class="btn-row" style="margin-top:.5rem">
        <a class="secondary" style="text-decoration:none;padding:.58rem .95rem;border-radius:9px;border:1px solid var(--border);color:var(--text)" href="/internal/v1/dashboard/conversation" target="_blank" rel="noopener">Open Volledige Chat &amp; Spraak →</a>
        <a class="secondary" style="text-decoration:none;padding:.58rem .95rem;border-radius:9px;border:1px solid var(--border);color:var(--text)" href="/">Open 3D Eva Podium →</a>
        <span id="msg-live-chat" class="status-msg"></span>
      </div>
    </div>

    <div class="grid2">
      <!-- 6B: Eva op je Telefoon / Tablet / TV (QR) -->
      <div class="module-card">
        <strong>B · Eva op je Telefoon, Tablet of TV (1 QR-scan)</strong>
        <p class="muted" style="margin:.3rem 0 .7rem">Scan met de camera van je iPhone of Android voor fullscreen 3D Eva, spraak en live gezinskaarten (<em>Eva Pocket</em>). Kies in Safari/Chrome <strong>Zet op beginscherm</strong> om haar als app te installeren.</p>
        <div class="field">
          <label for="dev-mode">Soort scherm / apparaat</label>
          <select id="dev-mode">
            <option value="owner_pocket">Mijn Telefoon — Eva Pocket (3D Live Spraak &amp; volledige toegang op /)</option>
            <option value="pocket">Gezinstelefoon — Eva Pocket (beperkte gezinskaarten &amp; Nederlandse spraak)</option>
            <option value="unifi_screen">Wandtablet / Keukenscherm (altijd-aan kamerportaal)</option>
            <option value="tv_cast">Woonkamer TV / Scherm (gedeeld gezichtspunt)</option>
            <option value="owner_browser">Tweede Laptop / Telefoon — Volledig Eigenaar-Beheer</option>
          </select>
        </div>
        <div class="field">
          <label for="dev-label">Naam van dit apparaat</label>
          <input id="dev-label" value="Telefoon van Jaap" maxlength="80">
        </div>
        <button id="dev-qr-btn" class="primary" type="button">Maak QR-code voor apparaat</button>
        <span id="msg-dev" class="status-msg"></span>

        <div id="dev-qr-wrap" class="qr-box" hidden>
          <img id="dev-qr-img" alt="Apparaat QR-code">
          <div>
            <strong id="dev-qr-title">Scan met je telefooncamera</strong>
            <p class="muted" style="margin:.35rem 0">Zorg dat je telefoon op hetzelfde thuisnetwerk (wifi) zit en scan deze code, of open de link:</p>
            <p style="word-break:break-all;margin:.35rem 0"><a id="dev-qr-url" href="#" target="_blank" rel="noopener" style="color:#8de8ff;font-size:.88rem"></a></p>
          </div>
        </div>

        <ul id="dev-grants-list" class="grant-list"></ul>
      </div>

      <!-- 6C: Telegram 1-Scan Zonder Gebruikers-ID -->
      <div class="module-card">
        <strong>C · Privé Telegram voor jou &amp; je gezin (zonder gebruikers-ID's)</strong>
        <p class="muted" style="margin:.3rem 0 .7rem">Onbekenden worden 100% genegeerd. Plak eenmalig je <code>@BotFather</code>-token, scan de QR-code en tik op <strong>Start</strong> in Telegram — Eva herkent je automatisch en stuurt direct een bericht terug.</p>
        <div class="field">
          <label for="tg-contact-token" id="tg-token-lbl">BotFather-token</label>
          <input id="tg-contact-token" type="password" autocomplete="off" placeholder="123456789:ABCdef...">
        </div>
        <div class="grid2">
          <div class="field">
            <label for="tg-person-role">Wie koppelen?</label>
            <select id="tg-person-role">
              <option value="owner">Mijzelf (Eigenaar)</option>
              <option value="household">Gezinslid (gescheiden privécontext)</option>
            </select>
          </div>
          <div class="field">
            <label for="tg-person-name">Naam</label>
            <input id="tg-person-name" placeholder="bijv. Jaap of Lola" maxlength="60">
          </div>
        </div>
        <div id="tg-family-chips" class="chip-row"></div>
        <button id="tg-magic-btn" class="primary" type="button">Genereer 1-scan Telegram QR</button>
        <span id="msg-tg-magic" class="status-msg"></span>

        <div id="tg-qr-wrap" class="qr-box" hidden>
          <img id="tg-qr-img" alt="Telegram Koppel QR">
          <div>
            <strong id="tg-qr-title">Scan &amp; tik op 'Start' in Telegram</strong>
            <p id="tg-qr-status" class="muted" style="margin:.35rem 0">Wachten tot je op Start tikt in Telegram…</p>
            <p style="word-break:break-all;margin:.35rem 0"><a id="tg-qr-url" href="#" target="_blank" rel="noopener" style="color:#8de8ff;font-weight:700">Open direct in Telegram →</a></p>
          </div>
        </div>

        <ul id="tg-contacts-list" class="grant-list"></ul>
      </div>
    </div>
  </section>
</main>

<script>
(() => {
  let state = null;
  let codexTimer = null;
  let tgPollTimer = null;

  const $ = (id) => document.getElementById(id);
  function svgToDataUri(svg) {
    return 'data:image/svg+xml;utf8,' + encodeURIComponent(svg);
  }
  function showMsg(el, text, isErr=false) {
    el.textContent = text || '';
    el.classList.toggle('err', !!isErr);
  }
  async function api(path, method='GET', body=null) {
    const opts = {method, credentials:'same-origin', cache:'no-store', headers:{}};
    if (body !== null) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || 'Actie mislukt');
    return data;
  }
  function setTab(idx) {
    document.querySelectorAll('.tab').forEach((t, i) => t.classList.toggle('active', i === idx));
    document.querySelectorAll('.panel').forEach((p, i) => p.classList.toggle('active', i === idx));
    if (idx === 4 && state) renderSummary();
    if (idx === 5) loadContactHub().catch(() => {});
  }
  document.querySelectorAll('.tab').forEach((btn, idx) => btn.addEventListener('click', () => setTab(idx)));

  function renderTopbar(rt) {
    $('hdr-dot').classList.toggle('ok', !!rt.core_ready);
    const dbOk = rt.database === 'ready';
    const memOk = rt.hindsight_healthy || rt.memory_projection === 'ready';
    const modOk = rt.model_provider === 'ready';
    $('pill-db').textContent = 'Database: ' + (dbOk ? 'gereed' : rt.database);
    $('pill-db').className = 'pill ' + (dbOk ? 'ok' : '');
    $('pill-mem').textContent = 'Geheugen: ' + (memOk ? 'gereed' : rt.memory_projection);
    $('pill-mem').className = 'pill ' + (memOk ? 'ok' : '');
    $('pill-model').textContent = 'AI-Model: ' + (modOk ? 'gereed' : rt.model_provider);
    $('pill-model').className = 'pill ' + (modOk ? 'ok' : '');
    const tgPill = $('pill-tg');
    tgPill.hidden = !rt.telegram_ready;
    tgPill.className = 'pill ok';

    const showLinks = !!rt.dashboard_proxy_ready;
    $('open-chat').hidden = !showLinks;
    $('open-stage').hidden = !showLinks;
    $('open-dash').hidden = !showLinks;
    if (rt.conversation_url) $('open-chat').href = rt.conversation_url;
    if (rt.holostage_url) $('open-stage').href = rt.holostage_url;
    if (rt.dashboard_url) $('open-dash').href = rt.dashboard_url;
  }

  function renderProfile(snap) {
    $('owner-name').value = snap.profile.owner_name || '';
    $('family-members').value = (snap.profile.family_members || []).join(', ');
    $('install-name').value = snap.profile.installation_name || 'Eva thuis';
    const curLang = snap.profile.language || 'nl-NL';
    const langSel = $('profile-lang');
    if (langSel && !Array.from(langSel.options).some((o) => o.value === curLang)) {
      const opt = document.createElement('option');
      opt.value = curLang;
      opt.textContent = curLang;
      langSel.appendChild(opt);
    }
    langSel.value = curLang;
    document.documentElement.lang = curLang.split('-')[0] || 'nl';
    if ($('welcome-lang-badge')) $('welcome-lang-badge').textContent = curLang;
    document.querySelectorAll('.lang-quick-pill').forEach(b => {
      b.style.borderColor = (b.dataset.lang === curLang) ? 'var(--accent)' : '';
    });
    $('profile-tz').value = snap.profile.time_zone || 'Europe/Amsterdam';
    const hw = snap.hardware;
    $('hw-detected').textContent = `${hw.hostname} · ${hw.architecture} · ${hw.cpu_count} cores · ${hw.ram_gib} GB RAM · ${hw.disk_free_gib} GB vrije schijf (aanbevolen: ${hw.recommended_tier})`;
    const sel = $('hw-tier');
    sel.replaceChildren();
    hw.tiers.forEach(t => {
      const opt = document.createElement('option');
      opt.value = t.tier;
      opt.textContent = t.label;
      sel.append(opt);
    });
    sel.value = hw.selected_tier;
    const updateTierDesc = () => {
      const found = hw.tiers.find(t => t.tier === sel.value);
      $('hw-tier-desc').textContent = found ? `${found.summary} (Postgres shared_buffers=${found.postgres_shared_buffers_mb}MB, Hindsight threads=${found.hindsight_threads})` : '';
    };
    sel.onchange = updateTierDesc;
    updateTierDesc();
  }

  function applyPresetToFields(preset) {
    $('char-temp').value = preset.temperament.join(', ');
    $('char-humour').value = preset.humour;
    $('char-voice').value = preset.voice_qualities.join(', ');
    $('char-proactivity').value = preset.proactivity;
    document.querySelectorAll('#char-presets .preset').forEach(el => {
      el.classList.toggle('selected', el.dataset.preset === preset.preset_id);
    });
    updateCharacterPreview();
  }

  let previewTimer = null;
  function updateCharacterPreview() {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(async () => {
      const selected = document.querySelector('#char-presets .preset.selected')?.dataset.preset || 'warm_huisgenoot';
      try {
        const pv = await api('/internal/v1/appliance/character/preview', 'POST', {
          preset_id: selected,
          display_name: $('char-name').value,
          owner_name: $('owner-name').value,
          proactivity: $('char-proactivity').value,
          temperament: $('char-temp').value,
          humour: $('char-humour').value
        });
        $('prev-user').textContent = pv.user_prompt;
        $('prev-eva').textContent = pv.assistant_reply;
        $('prev-init').textContent = pv.initiative_note;
      } catch {}
    }, 180);
  }

  function renderCharacter(snap) {
    const ch = snap.character;
    const box = $('char-presets');
    box.replaceChildren();
    ch.presets.forEach(p => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'preset' + (p.preset_id === ch.preset_id ? ' selected' : '');
      btn.dataset.preset = p.preset_id;
      btn.innerHTML = `<strong>${p.label}</strong><span>${p.tagline}</span>`;
      btn.addEventListener('click', () => applyPresetToFields(p));
      box.append(btn);
    });
    $('char-name').value = ch.display_name || 'Eva';
    $('char-pronouns').value = (ch.pronouns || ['zij','haar']).join(', ');
    $('char-temp').value = (ch.temperament || []).join(', ');
    $('char-humour').value = ch.humour || '';
    $('char-voice').value = (ch.voice_qualities || []).join(', ');
    $('char-proactivity').value = ch.proactivity || 'balanced';
    $('char-rules').value = ch.custom_rules || '';
    $('rollback-char').disabled = !ch.can_rollback;
    $('char-version').textContent = `Ondertekend IdentityPack versie ${ch.pack_version}`;
    if (ch.preview) {
      $('prev-user').textContent = ch.preview.user_prompt;
      $('prev-eva').textContent = ch.preview.assistant_reply;
      $('prev-init').textContent = ch.preview.initiative_note;
    }
    ['char-name','char-temp','char-humour','char-proactivity','owner-name'].forEach(id => {
      $(id).oninput = updateCharacterPreview;
      $(id).onchange = updateCharacterPreview;
    });
  }

  function renderModel(snap) {
    const cx = snap.model.codex;
    showMsg($('codex-state'), cx.detail + (cx.account_id ? ` (${cx.account_id})` : ''), !cx.logged_in);
    $('codex-start').textContent = cx.logged_in ? 'Opnieuw inloggen met ChatGPT' : 'Inloggen met ChatGPT';
    const sel = $('api-preset');
    sel.replaceChildren();
    snap.model.api_presets.forEach(p => {
      const opt = document.createElement('option');
      opt.value = p.preset_id;
      opt.textContent = p.label;
      sel.append(opt);
    });
    const syncPreset = () => {
      const p = snap.model.api_presets.find(x => x.preset_id === sel.value);
      if (p) {
        $('api-model').value = p.default_model;
        $('api-endpoint').value = p.default_endpoint;
        $('api-hint').textContent = p.hint_nl || '';
        $('api-key-wrap').hidden = p.requires_api_key === false;
      }
    };
    sel.onchange = syncPreset;
    syncPreset();
    $('spend-cap').value = snap.hardware.monthly_spend_eur ?? 0;
    $('reasoning-effort').value = snap.model.reasoning_effort || 'medium';
  }

  function renderModules(snap) {
    const wrap = $('modules-container');
    wrap.replaceChildren();
    snap.modules.forEach(m => {
      const card = document.createElement('div');
      card.className = 'module-card' + (m.config.enabled ? ' enabled' : '');
      const head = document.createElement('div');
      head.className = 'module-head';
      head.innerHTML = `<div><strong>${m.title}</strong> <span class="muted">(${m.ram_hint})</span><div class="muted">${m.summary}</div></div>`;
      const sw = document.createElement('label');
      sw.className = 'switch-wrap';
      const chk = document.createElement('input');
      chk.type = 'checkbox';
      chk.checked = !!m.config.enabled;
      chk.addEventListener('change', () => card.classList.toggle('enabled', chk.checked));
      sw.append(chk, document.createTextNode('Aanzetten'));
      head.append(sw);
      card.append(head);

      const body = document.createElement('div');
      body.className = 'module-body';
      const fields = {};
      function addField(key, label, type='text', value='', placeholder='') {
        const div = document.createElement('div'); div.className = 'field';
        const lbl = document.createElement('label'); lbl.textContent = label;
        const inp = document.createElement('input'); inp.type = type; inp.value = value || ''; inp.placeholder = placeholder; inp.autocomplete = 'off';
        div.append(lbl, inp); body.append(div); fields[key] = inp;
      }

      if (m.module_id === 'telegram') {
        addField('bot_token', m.config.secret_present ? 'Bot-token (al opgeslagen; leeg laten om te behouden)' : 'Bot-token (van @BotFather)', 'password', '', '123456:ABC...');
        const tip = document.createElement('p');
        tip.className = 'muted';
        tip.style.margin = '.2rem 0 .6rem';
        tip.textContent = 'Geen zin om een numeriek ID op te zoeken? Bewaar je bot-token en koppel jezelf + gezinsleden met 1 QR-scan bij stap 6 (Contact & Telefoon).';
        body.append(tip);
      } else if (m.module_id === 'smart_home') {
        addField('url', 'Home Assistant URL', 'url', m.config.url || 'http://homeassistant.local:8123', 'http://homeassistant.local:8123');
        addField('token', m.config.secret_present ? 'Long-Lived Token (al opgeslagen; leeg laten = behouden)' : 'Long-Lived Access Token', 'password', '', 'Plak token');
        const effWrap = document.createElement('label'); effWrap.className = 'switch-wrap'; effWrap.style.marginBottom = '.6rem';
        const effChk = document.createElement('input'); effChk.type = 'checkbox'; effChk.checked = !!m.config.allow_effects;
        effWrap.append(effChk, document.createTextNode('Apparaten ook echt laten bedienen (uit = alleen meekijken)'));
        body.append(effWrap);
        fields.allow_effects = effChk;
      } else if (m.module_id === 'voice') {
        const div = document.createElement('div'); div.className = 'field';
        const lbl = document.createElement('label'); lbl.textContent = 'Spraakroute';
        const sel = document.createElement('select');
        sel.innerHTML = '<option value="browser_and_phone">Browser &amp; Telefoon</option><option value="household_speakers">Ook huiskamerspeakers</option>';
        sel.value = m.config.speaker_mode || 'browser_and_phone';
        div.append(lbl, sel); body.append(div); fields.speaker_mode = sel;
      } else if (m.module_id === 'holostage') {
        addField('device_label', 'Scherm- of apparaatnaam', 'text', m.config.device_label || 'Woonkamer / Tablet', 'Woonkamer tablet');
      } else if (m.module_id === 'digital_work') {
        const webWrap = document.createElement('label'); webWrap.className = 'switch-wrap'; webWrap.style.marginBottom = '.6rem';
        const webChk = document.createElement('input'); webChk.type = 'checkbox'; webChk.checked = m.config.allow_public_web !== false;
        webWrap.append(webChk, document.createTextNode('Openbare HTTPS-websites mogen bezoeken voor opdrachten'));
        body.append(webWrap);
        fields.allow_public_web = webChk;
      } else if (m.module_id === 'mail') {
        addField('inbox_id', 'Inbox-adres', 'text', m.config.inbox_id || '', 'eva@...');
        addField('api_key', m.config.secret_present ? 'API-sleutel (al opgeslagen; leeg laten = behouden)' : 'API-sleutel', 'password', '', 'Plak sleutel');
      }

      const row = document.createElement('div'); row.className = 'btn-row';
      const saveBtn = document.createElement('button'); saveBtn.type = 'button'; saveBtn.className = 'secondary'; saveBtn.textContent = 'Module bewaren';
      const msg = document.createElement('span'); msg.className = 'status-msg';
      function collectPayload() {
        const p = {enabled: chk.checked};
        Object.entries(fields).forEach(([k, el]) => {
          p[k] = el.type === 'checkbox' ? el.checked : el.value;
        });
        return p;
      }
      saveBtn.onclick = async () => {
        try {
          await api(`/internal/v1/appliance/modules/${m.module_id}`, 'POST', collectPayload());
          showMsg(msg, chk.checked ? 'Opgeslagen (ingeschakeld).' : 'Opgeslagen (uitgeschakeld).');
          await reloadStatus(false);
        } catch (e) { showMsg(msg, e.message, true); }
      };
      chk.addEventListener('change', () => {
        if (!chk.checked) {
          api(`/internal/v1/appliance/modules/${m.module_id}`, 'POST', {enabled: false}).catch(() => {});
        }
      });
      row.append(saveBtn);
      if (m.has_connection_test) {
        const testBtn = document.createElement('button'); testBtn.type = 'button'; testBtn.className = 'primary'; testBtn.textContent = 'Test verbinding';
        testBtn.onclick = async () => {
          showMsg(msg, 'Verbinding testen…');
          try {
            const res = await api(`/internal/v1/appliance/modules/${m.module_id}/test`, 'POST', collectPayload());
            showMsg(msg, res.detail || 'Verbinding geslaagd!');
            await reloadStatus(false);
          } catch (e) { showMsg(msg, e.message, true); }
        };
        row.append(testBtn);
      }
      row.append(msg);
      body.append(row);
      card.append(body);
      wrap.append(card);
    });
  }

  function renderSummary() {
    const activeMods = state.modules.filter(m => m.config.enabled).map(m => m.title);
    const box = $('summary-box');
    box.replaceChildren();
    const lines = [
      ['Eigenaar & gezin', `${state.profile.owner_name}` + (state.profile.family_members?.length ? ` (met ${state.profile.family_members.join(', ')})` : '')],
      ['Hardwareprofiel', `${state.hardware.selected_tier} (${state.hardware.ram_gib} GB RAM)`],
      ['Karakter', `${state.character.display_name} · ${(state.character.temperament || []).join(', ')}`],
      ['AI-Model', (state.model.codex.logged_in ? 'ChatGPT / Codex gekoppeld' : 'Nog niet ingelogd') + ` · maandplafond € ${state.hardware.monthly_spend_eur ?? 0}`],
      ['Actieve modules', activeMods.length ? activeMods.join(', ') : 'Alleen basis (Webdashboard & Geheugen)'],
    ];
    lines.forEach(([k, v]) => {
      const p = document.createElement('p'); p.style.margin = '.35rem 0';
      const b = document.createElement('strong'); b.textContent = k + ': ';
      p.append(b, document.createTextNode(v));
      box.append(p);
    });
  }

  async function reloadStatus(rerenderAll=true) {
    state = await api('/internal/v1/appliance/status');
    renderTopbar(state.runtime);
    if (rerenderAll) {
      renderProfile(state);
      renderCharacter(state);
      renderModel(state);
      renderModules(state);
      renderSummary();
    }
  }

  async function applyQuickLanguage(chosen) {
    try {
      const res = await api('/internal/v1/appliance/language', 'POST', {language: chosen});
      $('profile-lang').value = res.language || chosen;
      document.documentElement.lang = (res.short_code || chosen.split('-')[0] || 'nl');
      if ($('welcome-lang-badge')) $('welcome-lang-badge').textContent = `${res.language} · ${res.tts_voice || ''}`;
      document.querySelectorAll('.lang-quick-pill').forEach(b => {
        b.style.borderColor = (b.dataset.lang === (res.language || chosen)) ? 'var(--accent)' : '';
      });
      showMsg($('msg-profile'), `✓ ${res.label || chosen} (${res.primer_assistant || ''})`);
    } catch (e) { showMsg($('msg-profile'), e.message, true); }
  }
  document.querySelectorAll('.lang-quick-pill').forEach(b => b.addEventListener('click', () => applyQuickLanguage(b.dataset.lang)));
  $('profile-lang').addEventListener('change', () => applyQuickLanguage($('profile-lang').value));

  let lastVaultImportRaw = '';
  let lastVaultImportName = '';
  if ($('vault-imp-file')) {
    $('vault-imp-file').onchange = async (ev) => {
      const f = ev.target.files && ev.target.files[0];
      if (!f) return;
      if (f.size > 2 * 1024 * 1024) { showMsg($('msg-vault-imp'), 'Bestand te groot (max 2 MB)', true); return; }
      lastVaultImportRaw = await f.text();
      lastVaultImportName = f.name || '';
      try {
        const res = await api('/internal/v1/appliance/living/vault-import', 'POST', {content: lastVaultImportRaw, filename: lastVaultImportName, mode: 'preview'});
        showMsg($('msg-vault-imp'), res.summary_nl || `${res.count} items gevonden.`);
        const ul = $('vault-imp-list'); ul.replaceChildren();
        (res.candidates || []).forEach(c => {
          const li = document.createElement('li');
          const lbl = document.createElement('label'); lbl.style.display = 'flex'; lbl.style.gap = '.55rem'; lbl.style.alignItems = 'center'; lbl.style.cursor = 'pointer';
          const cb = document.createElement('input'); cb.type = 'checkbox'; cb.checked = Boolean(c.recommended_default); cb.dataset.candId = c.candidate_id;
          const sp = document.createElement('span');
          sp.textContent = `${c.title} (${c.service_kind})` + (c.base_url ? ` · ${c.base_url}` : '') + (c.username_masked ? ` · ${c.username_masked}` : '');
          lbl.append(cb, sp); li.append(lbl); ul.append(li);
        });
        $('vault-imp-all-btn').hidden = !(res.candidates && res.candidates.length);
      } catch (e) { showMsg($('msg-vault-imp'), e.message, true); }
    };
  }
  if ($('vault-imp-all-btn')) {
    $('vault-imp-all-btn').onclick = async () => {
      const ids = Array.from(document.querySelectorAll('#vault-imp-list input[type=checkbox]:checked')).map(el => el.dataset.candId);
      if (!ids.length) { showMsg($('msg-vault-imp'), 'Vink minimaal één item aan.', true); return; }
      try {
        const res = await api('/internal/v1/appliance/living/vault-import', 'POST', {content: lastVaultImportRaw, filename: lastVaultImportName, mode: 'import', selected_ids: ids});
        lastVaultImportRaw = ''; $('vault-imp-file').value = ''; $('vault-imp-list').replaceChildren(); $('vault-imp-all-btn').hidden = true;
        showMsg($('msg-vault-imp'), res.summary_nl || `${res.imported_count} items versleuteld geïmporteerd!`);
      } catch (e) { showMsg($('msg-vault-imp'), e.message, true); }
    };
  }

  $('save-profile').onclick = async () => {
    try {
      await api('/internal/v1/appliance/profile', 'POST', {
        owner_name: $('owner-name').value,
        family_members: $('family-members').value,
        installation_name: $('install-name').value,
        language: $('profile-lang').value,
        time_zone: $('profile-tz').value,
        tier: $('hw-tier').value,
      });
      showMsg($('msg-profile'), 'Opgeslagen!');
      await reloadStatus(false);
      setTab(1);
    } catch (e) { showMsg($('msg-profile'), e.message, true); }
  };

  $('save-char').onclick = async () => {
    const selected = document.querySelector('#char-presets .preset.selected')?.dataset.preset || 'warm_huisgenoot';
    try {
      const res = await api('/internal/v1/appliance/character', 'POST', {
        preset_id: selected,
        display_name: $('char-name').value,
        pronouns: $('char-pronouns').value,
        language: $('profile-lang').value,
        temperament: $('char-temp').value,
        humour: $('char-humour').value,
        voice_qualities: $('char-voice').value,
        proactivity: $('char-proactivity').value,
        custom_rules: $('char-rules').value,
        soul_markdown: $('soul-raw').value,
      });
      showMsg($('msg-char'), 'Karakter ondertekend en opgeslagen!');
      $('rollback-char').disabled = !res.character?.can_rollback;
      await reloadStatus(false);
      setTab(2);
    } catch (e) { showMsg($('msg-char'), e.message, true); }
  };

  $('rollback-char').onclick = async () => {
    try {
      await api('/internal/v1/appliance/character/rollback', 'POST', {});
      showMsg($('msg-char'), 'Vorig karakter teruggezet.');
      await reloadStatus(true);
    } catch (e) { showMsg($('msg-char'), e.message, true); }
  };

  $('codex-start').onclick = async () => {
    showMsg($('codex-state'), 'Login starten…');
    try {
      const res = await api('/internal/v1/appliance/model/codex/start', 'POST', {});
      if (res.status === 'logged_in') {
        $('codex-device').hidden = true;
        showMsg($('codex-state'), res.detail);
        await reloadStatus(false);
        return;
      }
      $('codex-device').hidden = false;
      $('codex-url').href = res.verification_url || 'https://auth.openai.com/codex/device';
      $('codex-url').textContent = res.verification_url || 'Open OpenAI loginpagina';
      $('codex-code').textContent = res.user_code || '(zie loginpagina)';
      showMsg($('codex-state'), 'Wacht op afronding van de browser-login…');
      clearInterval(codexTimer);
      codexTimer = setInterval(async () => {
        const poll = await api('/internal/v1/appliance/model/codex/status');
        if (poll.logged_in) {
          clearInterval(codexTimer);
          $('codex-device').hidden = true;
          showMsg($('codex-state'), poll.detail);
          await reloadStatus(false);
        }
      }, 2500);
    } catch (e) { showMsg($('codex-state'), e.message, true); }
  };

  $('api-save').onclick = async () => {
    const p = state.model.api_presets.find(x => x.preset_id === $('api-preset').value) || {};
    showMsg($('msg-api'), 'API-verbinding testen…');
    try {
      const res = await api('/internal/v1/appliance/model/api', 'POST', {
        kind: p.kind || 'openai_compatible',
        label: p.label || 'API-model',
        model: $('api-model').value,
        endpoint: $('api-endpoint').value,
        api_key: $('api-key').value,
      });
      $('api-key').value = '';
      showMsg($('msg-api'), res.detail || 'API-model opgeslagen!');
      await reloadStatus(false);
    } catch (e) { showMsg($('msg-api'), e.message, true); }
  };

  $('save-budget').onclick = async () => {
    try {
      await api('/internal/v1/appliance/model/budget', 'POST', {
        monthly_spend_eur: Number($('spend-cap').value || 0),
        reasoning_effort: $('reasoning-effort').value,
      });
      showMsg($('msg-budget'), 'AI-instellingen bewaard!');
      await reloadStatus(false);
      setTab(3);
    } catch (e) { showMsg($('msg-budget'), e.message, true); }
  };

  $('to-apply').onclick = () => setTab(4);
  $('to-contact-btn').onclick = () => setTab(5);

  $('import-file').onchange = async (ev) => {
    const file = ev.target.files?.[0];
    if (!file) return;
    try {
      const parsed = JSON.parse(await file.text());
      await api('/internal/v1/appliance/import', 'POST', parsed);
      showMsg($('msg-apply'), 'Profiel & karakter ingeladen! Klik op Eva opslaan & activeren.');
      await reloadStatus(true);
    } catch (e) {
      showMsg($('msg-apply'), 'Importeren mislukt: ' + e.message, true);
    } finally {
      ev.target.value = '';
    }
  };

  $('apply-btn').onclick = async () => {
    const btn = $('apply-btn');
    btn.disabled = true;
    showMsg($('msg-apply'), 'Bezig met opslaan en toepassen…');
    $('apply-steps').replaceChildren();
    try {
      const res = await api('/internal/v1/appliance/apply', 'POST', {});
      (res.steps || []).forEach(s => {
        const li = document.createElement('li');
        li.textContent = `[${s.status}] ${s.step}: ${s.detail}`;
        $('apply-steps').append(li);
      });
      showMsg($('msg-apply'), res.restart_requested && res.runtime?.core_ready
        ? 'Eva is klaar. Ga naar 6. Contact & Telefoon om haar te testen.'
        : 'Instellingen opgeslagen, maar Eva is nog niet klaar. Controleer de status hieronder.');
      await reloadStatus(false);
    } catch (e) {
      showMsg($('msg-apply'), e.message, true);
    } finally {
      btn.disabled = false;
    }
  };

  // --- TAB 6: Contact Hub (Live Chat, Eva Pocket QR & 1-Scan Telegram) ---
  function renderDeviceGrants(grants) {
    const ul = $('dev-grants-list');
    ul.replaceChildren();
    (grants || []).forEach(g => {
      const li = document.createElement('li');
      const left = document.createElement('span');
      left.textContent = `${g.label} · ${g.form_factor}`;
      const rev = document.createElement('button');
      rev.type = 'button';
      rev.className = 'secondary';
      rev.style.padding = '.3rem .65rem';
      rev.style.fontSize = '.8rem';
      rev.textContent = 'Intrekken';
      rev.onclick = async () => {
        try {
          const res = await api(`/internal/v1/appliance/contact/device/${encodeURIComponent(g.grant_id)}/revoke`, 'POST', {});
          renderDeviceGrants(res.device_grants);
        } catch (e) { showMsg($('msg-dev'), e.message, true); }
      };
      li.append(left, rev);
      ul.append(li);
    });
  }

  function renderTelegramContacts(contacts) {
    const ul = $('tg-contacts-list');
    ul.replaceChildren();
    (contacts || []).forEach(c => {
      const li = document.createElement('li');
      const left = document.createElement('span');
      const roleLbl = c.role === 'owner' ? 'Eigenaar' : 'Gezin';
      left.textContent = `${c.name} (${roleLbl})` + (c.username ? ` · @${c.username}` : '');
      const rem = document.createElement('button');
      rem.type = 'button';
      rem.className = 'secondary';
      rem.style.padding = '.3rem .65rem';
      rem.style.fontSize = '.8rem';
      rem.textContent = 'Ontkoppel';
      rem.onclick = async () => {
        try {
          const res = await api(`/internal/v1/appliance/contact/telegram/${c.telegram_user_id}/remove`, 'POST', {});
          renderTelegramContacts(res.contacts);
          await reloadStatus(false);
        } catch (e) { showMsg($('msg-tg-magic'), e.message, true); }
      };
      li.append(left, rem);
      ul.append(li);
    });
  }

  async function loadContactHub() {
    const hub = await api('/internal/v1/appliance/contact');
    const owner = hub.owner_name || 'Jaap';
    if (!$('dev-label').dataset.touched) {
      $('dev-label').value = `Telefoon van ${owner}`;
    }
    if (!$('tg-person-name').value) {
      $('tg-person-name').value = owner;
    }
    $('tg-token-lbl').textContent = hub.telegram.token_saved
      ? `BotFather-token (opgeslagen${hub.telegram.bot_username ? ' · @' + hub.telegram.bot_username : ''}; leeg laten = behouden)`
      : 'BotFather-token (eenmalig plakken van @BotFather)';

    const chips = $('tg-family-chips');
    chips.replaceChildren();
    const mkChip = (name, role) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'chip';
      b.textContent = role === 'owner' ? `Koppel ${name} (Eigenaar)` : `Nodig ${name} uit`;
      b.onclick = () => {
        $('tg-person-role').value = role;
        $('tg-person-name').value = name;
      };
      chips.append(b);
    };
    mkChip(owner, 'owner');
    (hub.family_members || []).forEach(fm => mkChip(fm, 'household'));

    renderDeviceGrants(hub.device_grants);
    renderTelegramContacts(hub.telegram.contacts);
  }

  $('dev-label').oninput = () => { $('dev-label').dataset.touched = '1'; };
  $('dev-mode').onchange = () => {
    const owner = state?.profile?.owner_name || 'Jaap';
    const map = {
      pocket: `Telefoon van ${owner}`,
      unifi_screen: 'Wandtablet Woonkamer',
      tv_cast: 'Woonkamer TV',
      owner_browser: `Tweede scherm van ${owner}`,
    };
    $('dev-label').value = map[$('dev-mode').value] || 'Mijn Apparaat';
  };

  $('dev-qr-btn').onclick = async () => {
    showMsg($('msg-dev'), 'QR-code aanmaken…');
    try {
      const res = await api('/internal/v1/appliance/contact/device', 'POST', {
        mode: $('dev-mode').value,
        label: $('dev-label').value,
      });
      $('dev-qr-img').src = svgToDataUri(res.qr_svg);
      $('dev-qr-url').href = res.url;
      $('dev-qr-url').textContent = res.short_code
        ? `📺 Zonder camera? Open /koppel en typ: ${res.short_code}  ·  of open link`
        : res.url;
      $('dev-qr-wrap').hidden = false;
      if (res.device_grants) renderDeviceGrants(res.device_grants);
      showMsg($('msg-dev'), res.short_code ? `Klaar! Scan de QR-code of typ op /koppel de schermcode ${res.short_code} (5 min geldig).` : 'Klaar! Scan de QR-code met je camera.');
    } catch (e) { showMsg($('msg-dev'), e.message, true); }
  };

  $('tg-person-role').onchange = () => {
    const owner = state?.profile?.owner_name || 'Jaap';
    const fam = state?.profile?.family_members?.[0] || '';
    $('tg-person-name').value = $('tg-person-role').value === 'owner' ? owner : fam;
  };

  $('tg-magic-btn').onclick = async () => {
    showMsg($('msg-tg-magic'), 'Telegram-koppeling voorbereiden…');
    try {
      const res = await api('/internal/v1/appliance/contact/telegram/start', 'POST', {
        bot_token: $('tg-contact-token').value,
        role: $('tg-person-role').value,
        person_name: $('tg-person-name').value,
      });
      $('tg-contact-token').value = '';
      $('tg-qr-img').src = svgToDataUri(res.qr_svg);
      $('tg-qr-url').href = res.deep_link;
      $('tg-qr-status').textContent = `Wachten tot ${res.person_name} op 'Start' tikt in @${res.bot_username}…`;
      $('tg-qr-wrap').hidden = false;
      showMsg($('msg-tg-magic'), '');
      clearInterval(tgPollTimer);
      tgPollTimer = setInterval(async () => {
        try {
          const st = await api('/internal/v1/appliance/contact/telegram/status');
          renderTelegramContacts(st.contacts);
          if (st.status === 'linked') {
            clearInterval(tgPollTimer);
            $('tg-qr-status').textContent = `Gelukt! ${st.linked_contact?.name || res.person_name} is gekoppeld en heeft een welkomstbericht ontvangen op Telegram.`;
            showMsg($('msg-tg-magic'), 'Telegram-contact actief!');
            await reloadStatus(false);
          } else if (st.status === 'expired') {
            clearInterval(tgPollTimer);
            $('tg-qr-status').textContent = 'Uitnodiging verlopen (10 min). Klik opnieuw om een verse QR te maken.';
          }
        } catch {}
      }, 2000);
    } catch (e) { showMsg($('msg-tg-magic'), e.message, true); }
  };

  async function sendLiveTestMessage(promptText) {
    const btn = $('live-chat-send');
    if (btn.disabled) return;
    const text = (promptText || $('live-chat-in').value || '').trim();
    if (!text) { $('live-chat-in').focus(); return; }
    const out = $('live-chat-out');
    btn.disabled = true;
    out.classList.remove('muted');
    out.textContent = 'Eva luistert en schrijft…';
    showMsg($('msg-live-chat'), '');
    const t0 = performance.now();
    let reader;
    try {
      const response = await fetch('/internal/v1/dashboard/conversation/respond', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'Accept': 'application/x-ndjson'},
        body: JSON.stringify({text}),
      });
      const mediaType = (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
      if (!response.ok || !response.body || mediaType !== 'application/x-ndjson') {
        if (response.body) void response.body.cancel().catch(() => {});
        throw new Error('unconfirmed');
      }
      reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buf = '', draft = '', firstTokenMs = null;
      while (true) {
        const {value, done} = await reader.read();
        buf += decoder.decode(value, {stream: !done});
        let nl;
        while ((nl = buf.indexOf('\\n')) >= 0) {
          const line = buf.slice(0, nl).trim();
          buf = buf.slice(nl + 1);
          if (!line) continue;
          const ev = JSON.parse(line);
          if (ev.contract === 'EvaTextDelta/v1' && typeof ev.text === 'string') {
            if (firstTokenMs === null) firstTokenMs = Math.round(performance.now() - t0);
            draft += ev.text;
            out.textContent = draft + ' ▍ (voorlopig)';
          } else if (ev.contract === 'EvaInternalGroundedReply/v1') {
            if (typeof ev.text !== 'string' || !ev.text.trim()) throw new Error('unconfirmed');
            out.textContent = ev.text;
            const totalMs = Math.round(performance.now() - t0);
            const ft = firstTokenMs !== null ? `eerste woord na ${firstTokenMs} ms · ` : '';
            showMsg($('msg-live-chat'), `Live contact geslaagd (${ft}totaal ${totalMs} ms · ${ev.provider || 'actief'})`);
            return;
          } else if (ev.contract === 'EvaTextStreamError/v1') {
            throw new Error(ev.code === 'provider_rate_limited' ? 'provider_rate_limited' : 'unconfirmed');
          }
        }
        if (done) throw new Error('unconfirmed');
      }
    } catch (e) {
      out.textContent = 'Geen bevestigd antwoord ontvangen. Het bericht is niet opnieuw verstuurd.';
      showMsg($('msg-live-chat'), e.message === 'provider_rate_limited'
        ? 'Het AI-model meldde tijdelijk een gebruikslimiet.'
        : 'Controleer of de verbinding en het AI-model beschikbaar zijn.', true);
    } finally {
      if (reader) {
        void reader.cancel().catch(() => {});
        reader.releaseLock();
      }
      btn.disabled = false;
    }
  }

  $('live-chat-send').onclick = () => sendLiveTestMessage();
  $('live-chat-in').addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') { ev.preventDefault(); sendLiveTestMessage(); }
  });
  document.querySelectorAll('.quick-prompt').forEach(btn => {
    btn.onclick = () => {
      if ($('live-chat-send').disabled) return;
      $('live-chat-in').value = btn.dataset.prompt || '';
      sendLiveTestMessage(btn.dataset.prompt);
    };
  });

  reloadStatus(true).catch(() => {});
})();
</script>
</body>
</html>"""


def _wall_call_health(value: object) -> str:
    """Only allow bounded counters and protocol states. Never log client strings."""
    reasons = ("manual", "page", "disconnected", "peer", "channel", "opening_timeout",
               "opening_failed", "delegation", "dial", "setup", "idle")
    if not isinstance(value, dict) or value.get("reason") not in reasons:
        return ""
    fields = [f"reason={value['reason']}"]
    if value.get("peer") in ("new", "connecting", "connected", "disconnected", "failed", "closed"):
        fields.append(f"peer={value['peer']}")
    for key in ("ready", "provider", "opening", "input", "waiting", "answer", "local_wake", "opening_sent", "user_turn", "early_reply"):
        if type(value.get(key)) is bool:
            fields.append(f"{key}={int(value[key])}")
    for key in ("duration_ms", "received", "sent", "lost", "up_lost", "concealed", "jitter_ms", "core_ms", "queue_ms", "play_ms", "pcm_blocks", "playback_code", "handoffs", "no_final", "submitted", "core_replies", "played_replies"):
        number = value.get(key)
        if type(number) is int and 0 <= number <= 120_000_000:
            fields.append(f"{key}={number}")
    return " ".join(fields)


def _asset_not_modified(request: Request, etag: str) -> bool:
    return any(value.strip() == "*" or etag in {
        tag.strip().removeprefix("W/") for tag in value.split(",")
    } for value in request.headers.getlist("if-none-match"))


def create_appliance_wizard_app(
    service: ApplianceSetupPort, *, pocket_approval: PocketBrowserPort | None = None,
) -> FastAPI:
    """Create the FastAPI application for the 1-click Eva appliance & character wizard."""
    app = FastAPI(title="Eva Appliance Wizard", docs_url=None, redoc_url=None, openapi_url=None)
    install_runtime_source_route(app, __file__)
    def _client_host(request: Request) -> str | None:
        return request.client.host if request.client else None

    def _require_lan(request: Request) -> str:
        host = _client_host(request)
        if not service.client_permitted(host):
            raise HTTPException(
                status_code=403,
                detail="alleen toegankelijk vanaf dit apparaat of je eigen thuisnetwerk",
            )
        return host or "unknown"
    def _require_same_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        host_header = request.headers.get("host")
        if origin is not None and host_header and origin != f"{request.url.scheme}://{host_header}":
            raise HTTPException(status_code=403, detail="herkomst geweigerd")

    def _require_session(request: Request) -> None:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            raise HTTPException(status_code=401, detail="koppeling vereist")

    from eva.adapters.api.wall_school import install_wall_school
    school_page = install_wall_school(app, service, _require_session, _require_same_origin, _SESSION_COOKIE, _DASHBOARD_STATIC_DIR)
    async def _read_json(request: Request, *, max_bytes: int = 32_768) -> dict[str, Any]:
        raw = await request.body()
        if len(raw) > max_bytes:
            raise HTTPException(status_code=413, detail="invoer te groot")
        try:
            data = json.loads(raw.decode("utf-8") if raw else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="ongeldige JSON-invoer") from exc
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="JSON-object vereist")
        return data

    def _call(fn, *args, **kwargs) -> JSONResponse:
        try:
            payload = fn(*args, **kwargs)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if isinstance(status_code, int) and 400 <= status_code < 600:
                raise HTTPException(status_code=status_code, detail=str(exc)) from exc
            raise
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    async def _dispatch(fn, *args, **kwargs):
        try:
            payload = await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if isinstance(status_code, int) and 400 <= status_code < 600:
                raise HTTPException(status_code=status_code, detail=str(exc)) from exc
            raise
        return payload

    async def _acall(fn, *args, **kwargs) -> JSONResponse:
        return JSONResponse(await _dispatch(fn, *args, **kwargs), headers=_SECURITY_HEADERS)

    @app.exception_handler(HTTPException)
    async def _error_handler(_request: Request, error: HTTPException) -> JSONResponse:
        return JSONResponse(
            {"detail": error.detail},
            status_code=error.status_code,
            headers=_SECURITY_HEADERS,
        )

    def _request_origin(request: Request) -> str:
        host = request.headers.get("host") or "127.0.0.1:8765"
        return f"{request.url.scheme}://{host}"

    @app.options("/internal/v1/appliance/ping")
    def options_ping(request: Request) -> Response:
        _require_lan(request)
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Cache-Control": "no-store",
            },
        )

    @app.get("/internal/v1/appliance/ping")
    def get_ping(request: Request) -> JSONResponse:
        _require_lan(request)
        return JSONResponse(
            service.public_ping(),
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/pair", response_class=HTMLResponse)
    def pair_page(request: Request) -> Response:
        _require_lan(request)
        if request.query_params.get("kiosk") == "1" and service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return RedirectResponse(url="/?kiosk=1#", status_code=303, headers=_SECURITY_HEADERS)
        return HTMLResponse(_PAIR_HTML, headers=_SECURITY_HEADERS)

    @app.get("/", response_class=HTMLResponse)
    def root_page(request: Request) -> Response:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return HTMLResponse(_PAIR_HTML, status_code=401, headers=_SECURITY_HEADERS)
        q = request.query_params
        wall = q.get("kiosk") == "1" and q.get("pocket") != "1" and service.wall_as_default_kiosk()
        if wall and q.get("embedded") != "1" and "EvaUnifiDisplay/" in request.headers.get("user-agent", ""):
            from urllib.parse import urlencode
            return RedirectResponse("/wand?" + urlencode({k: q[k] for k in ("kiosk", "bord") if k in q}), 303, _SECURITY_HEADERS)
        page = WALL_DASHBOARD_HTML if wall and q.get("stage") != "1" else IMMERSIVE_STAGE_HTML
        return HTMLResponse(school_page(request, page), headers=_STAGE_SECURITY_HEADERS)

    @app.get("/wand", response_class=HTMLResponse)
    def wall_dashboard_page(request: Request) -> HTMLResponse:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return HTMLResponse(_PAIR_HTML, status_code=401, headers=_SECURITY_HEADERS)
        from eva.adapters.api.wall_media import android_page
        html = android_page(request, WALL_DASHBOARD_HTML, school_page(request, WALL_DASHBOARD_HTML), _DASHBOARD_STATIC_DIR)
        return HTMLResponse(html, headers=_STAGE_SECURITY_HEADERS)

    @app.get("/herstel", response_class=HTMLResponse)
    def recovery_page(request: Request) -> Response:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return RedirectResponse(url="/pair", status_code=302, headers=_SECURITY_HEADERS)
        return HTMLResponse(recovery_html(), headers=_SECURITY_HEADERS)

    @app.get("/beheer", response_class=HTMLResponse)
    def beheer_page(request: Request) -> HTMLResponse:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return HTMLResponse(_PAIR_HTML, status_code=401, headers=_SECURITY_HEADERS)
        return HTMLResponse(_APP_HTML, headers=_SECURITY_HEADERS)

    @app.get("/sw.js")
    def get_pocket_service_worker(request: Request) -> Response:
        _require_lan(request)
        return Response(
            content=_POCKET_SW_JS,
            media_type="application/javascript; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Service-Worker-Allowed": "/",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/internal/v1/appliance/pocket-icon.svg")
    def get_pocket_icon_svg(request: Request) -> Response:
        _require_lan(request)
        return Response(
            content=_POCKET_ICON_SVG,
            media_type="image/svg+xml; charset=utf-8",
            headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/appliance/pocket-manifest.json")
    def get_pocket_manifest(request: Request) -> JSONResponse:
        _require_lan(request)
        return JSONResponse(
            {
                "id": "/?pocket=1",
                "name": "Eva Pocket — Digitale Huisgenoot",
                "short_name": "Eva Pocket",
                "description": "Jouw eigen digitale huisgenoot op iPhone, Android en thuisnetwerk.",
                "start_url": "/?pocket=1",
                "scope": "/",
                "display": "standalone",
                "orientation": "portrait-primary",
                "background_color": "#050914",
                "theme_color": "#050914",
                "lang": "nl-NL",
                "icons": [
                    {
                        "src": "/internal/v1/appliance/pocket-icon.svg",
                        "sizes": "any",
                        "type": "image/svg+xml",
                        "purpose": "any maskable",
                    }
                ],
            },
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/appliance/push/status")
    async def get_web_push_status(request: Request) -> JSONResponse:
        _require_session(request)
        return await _acall(service.web_push_status)

    @app.post("/internal/v1/appliance/push/subscribe")
    async def post_web_push_subscribe(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.subscribe_web_push, await _read_json(request))

    @app.post("/internal/v1/appliance/push/unsubscribe")
    async def post_web_push_unsubscribe(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.unsubscribe_web_push, await _read_json(request))

    @app.post("/internal/v1/appliance/push/test")
    async def post_web_push_test(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw and raw.strip():
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        return await _acall(service.send_test_web_push, body)

    @app.get("/internal/v1/appliance/stage-assets/{asset_name}")
    def get_stage_asset(request: Request, asset_name: str) -> Response:
        _require_lan(request)
        has_owner = service.is_paired_session(request.cookies.get(_SESSION_COOKIE))
        has_welcome = request.cookies.get(_WELCOME_COOKIE) == "1"
        if not has_owner and not has_welcome:
            raise HTTPException(status_code=401, detail="koppeling vereist")
        media_type = _STAGE_ASSETS.get(asset_name)
        if media_type is None:
            raise HTTPException(status_code=404, detail="stage-bestand niet gevonden")
        asset_path = _CORTEX_STATIC_DIR / asset_name
        try:
            asset_stat = asset_path.stat()
        except (FileNotFoundError, NotADirectoryError):
            raise HTTPException(status_code=404, detail="stage-bestand niet beschikbaar") from None
        if not S_ISREG(asset_stat.st_mode):
            raise HTTPException(status_code=404, detail="stage-bestand niet beschikbaar")
        headers = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}
        response = FileResponse(asset_path, media_type=media_type, headers=headers, stat_result=asset_stat)
        etag = response.headers["etag"]
        if _asset_not_modified(request, etag):
            return Response(status_code=304, headers={**headers, "ETag": etag})
        return response

    @app.post("/internal/v1/appliance/pair-local")
    async def pair_local_loopback(request: Request) -> Response:
        client_key = _require_lan(request)
        _require_same_origin(request)
        host_hdr = (request.headers.get("host") or "").split(":", 1)[0].strip().lower()
        if host_hdr not in {"127.0.0.1", "localhost", "[::1]"}:
            raise HTTPException(status_code=403, detail="alleen rechtstreeks op deze pc toegestaan")
        try:
            session_id = service.exchange_loopback_session(remote_host=client_key)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 403)
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        response = Response(status_code=204, headers=_SECURITY_HEADERS)
        response.set_cookie(
            key=_SESSION_COOKIE,
            value=session_id,
            max_age=12 * 3600,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return response

    @app.get("/koppel", response_class=HTMLResponse)
    def koppel_page(request: Request) -> HTMLResponse:
        _require_lan(request)
        return HTMLResponse(_PAIR_HTML, headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/koppel-code")
    async def redeem_koppel_code(request: Request) -> JSONResponse:
        client_key = _require_lan(request)
        _require_same_origin(request)
        body = await _read_json(request)
        code = str(body.get("code", ""))
        try:
            res = service.redeem_short_pair_code(code, client_key=client_key)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 401)
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        response = JSONResponse(
            {
                "ok": True,
                "redirect_path": res["redirect_path"],
                "label": res["label"],
            },
            headers=_SECURITY_HEADERS,
        )
        if res.get("session_id"):
            response.set_cookie(
                key=_SESSION_COOKIE,
                value=str(res["session_id"]),
                max_age=int(res.get("cookie_ttl_s") or 30 * 86400),
                httponly=True,
                samesite="strict",
                secure=request.url.scheme == "https",
                path="/",
            )
        return response

    @app.post("/internal/v1/appliance/pair")
    async def pair_exchange(request: Request) -> Response:
        client_key = _require_lan(request)
        _require_same_origin(request)
        body = await _read_json(request)
        code = str(body.get("code", ""))
        try:
            session_id = service.exchange_pairing_code(code, client_key=client_key)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 401)
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        response = Response(status_code=204, headers=_SECURITY_HEADERS)
        clean_code = code.strip()
        if clean_code.startswith("EVA-DISP-"):
            cookie_ttl = 365 * 86400
        elif clean_code.startswith("EVA-PKT-"):
            cookie_ttl = 30 * 86400
        else:
            cookie_ttl = 12 * 3600
        response.set_cookie(
            key=_SESSION_COOKIE,
            value=session_id,
            max_age=cookie_ttl,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return response

    @app.get("/internal/v1/appliance/status")
    def get_status(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.status_snapshot)

    @app.post("/internal/v1/appliance/language")
    async def post_language(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.save_language_preference, await _read_json(request))

    @app.post("/internal/v1/appliance/profile")
    async def post_profile(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.save_profile_and_hardware, await _read_json(request))

    @app.post("/internal/v1/appliance/character/preview")
    async def post_char_preview(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.preview_character, await _read_json(request))

    @app.post("/internal/v1/appliance/character")
    async def post_character(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.save_character, await _read_json(request))

    @app.post("/internal/v1/appliance/character/rollback")
    async def post_character_rollback(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.rollback_character)

    @app.get("/internal/v1/appliance/character/soul-export")
    def get_soul_export(request: Request) -> PlainTextResponse:
        _require_session(request)
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": 'attachment; filename="SOUL.md"',
        }
        return PlainTextResponse(service.export_soul_markdown(), headers=headers)

    @app.post("/internal/v1/appliance/model/codex/start")
    async def post_codex_start(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.start_codex_login)

    @app.get("/internal/v1/appliance/model/codex/status")
    def get_codex_status(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.poll_codex_login)

    @app.post("/internal/v1/appliance/model/api")
    async def post_model_api(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.save_and_test_api_model, await _read_json(request))

    @app.post("/internal/v1/appliance/model/budget")
    async def post_model_budget(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.save_model_budget, await _read_json(request))

    @app.post("/internal/v1/appliance/modules/{module_id}")
    async def post_module(request: Request, module_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.save_module, module_id, await _read_json(request))

    @app.post("/internal/v1/appliance/modules/{module_id}/test")
    async def post_module_test(request: Request, module_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.test_module, module_id, await _read_json(request))

    @app.post("/internal/v1/appliance/apply")
    async def post_apply(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.apply_installation)

    @app.get("/internal/v1/appliance/export")
    def get_export(request: Request) -> JSONResponse:
        _require_session(request)
        bundle = service.export_portable_bundle()
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": 'attachment; filename="eva-appliance-profiel.json"',
        }
        return JSONResponse(bundle, headers=headers)

    @app.post("/internal/v1/appliance/import")
    async def post_import(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        raw = await request.body()
        if len(raw) > 262_144:
            raise HTTPException(status_code=413, detail="profielbestand te groot")
        try:
            payload = json.loads(raw.decode("utf-8") if raw else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="ongeldige JSON in profielbestand") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="profielbestand moet een JSON-object zijn")
        return await _acall(service.import_portable_bundle, payload)

    @app.get("/internal/v1/appliance/contact")
    def get_contact_hub(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.contact_hub_snapshot, base_origin=_request_origin(request))

    @app.post("/internal/v1/appliance/contact/device")
    async def post_contact_device(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(
            service.create_device_pairing,
            await _read_json(request),
            base_origin=_request_origin(request),
        )

    @app.post("/internal/v1/appliance/contact/device/{grant_id}/revoke")
    async def post_contact_device_revoke(request: Request, grant_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.revoke_device_pairing, grant_id)

    @app.post("/internal/v1/appliance/contact/telegram/start")
    async def post_contact_tg_start(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.start_telegram_magic_link, await _read_json(request))

    @app.get("/internal/v1/appliance/contact/telegram/status")
    def get_contact_tg_status(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.poll_telegram_magic_link)

    @app.post("/internal/v1/appliance/contact/telegram/{telegram_user_id}/remove")
    async def post_contact_tg_remove(request: Request, telegram_user_id: int) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.remove_telegram_contact, telegram_user_id)

    @app.post("/internal/v1/appliance/contact/test")
    async def post_contact_test(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.test_live_contact, await _read_json(request))

    @app.get("/internal/v1/appliance/living/state")
    def get_living_state(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.living_stage_snapshot, base_origin=_request_origin(request))

    @app.post("/internal/v1/appliance/living/turn")
    async def post_living_turn(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=524_288)
        return await _acall(service.handle_living_turn, body, base_origin=_request_origin(request))

    @app.post("/internal/v1/appliance/living/undo/{change_id}")
    async def post_living_undo(request: Request, change_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.undo_living_change, change_id)

    @app.post("/internal/v1/appliance/living/rules/{rule_index}/remove")
    async def post_living_remove_rule(request: Request, rule_index: int) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.remove_household_rule, rule_index)

    @app.post("/internal/v1/appliance/living/guest-mode")
    async def post_living_guest_mode(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(service.set_guest_mode, enabled=bool(body.get("enabled", False)))

    @app.post("/internal/v1/appliance/living/lan-scan")
    async def post_living_lan_scan(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.scan_lan_devices)

    @app.post("/internal/v1/appliance/living/lan-device/{device_id}")
    async def post_living_lan_device(request: Request, device_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(
            service.set_lan_device_consent,
            device_id,
            approved=bool(body.get("approved", True)),
        )

    @app.post("/internal/v1/appliance/living/member-welcome")
    async def post_living_member_welcome(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(
            service.create_member_welcome,
            await _read_json(request),
            base_origin=_request_origin(request),
        )

    @app.post("/internal/v1/appliance/living/speech")
    async def post_living_speech(request: Request) -> Response:
        _require_lan(request)
        has_owner = service.is_paired_session(request.cookies.get(_SESSION_COOKIE))
        has_welcome = request.cookies.get(_WELCOME_COOKIE) == "1"
        if not has_owner and not has_welcome:
            raise HTTPException(status_code=401, detail="koppeling vereist")
        _require_same_origin(request)
        body = await _read_json(request)
        synth = await asyncio.to_thread(service.synthesize_living_speech, str(body.get("text", "")))
        if synth is None:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        audio_bytes, media_type = synth
        return Response(
            content=audio_bytes,
            media_type=media_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    def _service_mp_dir() -> Any:
        fn: Any = getattr(service, "_model_providers_dir", None)
        return fn() if callable(fn) else None

    @app.get("/internal/v1/appliance/doorbell-tts/{clip_token}")
    async def get_doorbell_tts_clip(request: Request, clip_token: str) -> Response:
        _require_lan(request)
        from eva.operations.doorbell_reflex import read_doorbell_tts_clip

        hit = await asyncio.to_thread(read_doorbell_tts_clip, clip_token, mp_dir=_service_mp_dir())
        if hit is None:
            raise HTTPException(status_code=404, detail="clip verlopen of onbekend")
        audio_bytes, media_type = hit
        return Response(
            content=audio_bytes,
            media_type=media_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/appliance/people/face-status")
    async def get_people_face_status(request: Request) -> JSONResponse:
        _require_session(request)
        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore

        summary = await asyncio.to_thread(
            lambda: LocalFaceEnrollmentStore(_service_mp_dir()).status_summary()
        )
        return JSONResponse(summary, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/appliance/people/face-enroll")
    async def post_people_face_enroll(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        import base64 as _b64
        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore

        body = await _read_json(request, max_bytes=8_388_608)
        person = str(body.get("person") or body.get("member_id") or "").strip()
        role = str(body.get("role") or "bekende").strip()
        raw_b64 = str(body.get("image_b64") or "").strip()
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            img_bytes = _b64.b64decode(raw_b64, validate=False) if raw_b64 else b""
            res = await asyncio.to_thread(
                lambda: LocalFaceEnrollmentStore(_service_mp_dir()).enroll_photo(
                    person_or_member_id=person, image_bytes=img_bytes, default_role=role
                )
            )
            return JSONResponse(res, headers={"Cache-Control": "no-store"})
        except (ValueError, PermissionError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/internal/v1/appliance/people/face-delete")
    async def post_people_face_delete(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore

        body = await _read_json(request)
        person = str(body.get("person") or body.get("member_id") or "").strip()
        removed = await asyncio.to_thread(
            lambda: LocalFaceEnrollmentStore(_service_mp_dir()).delete_person_faces(person)
        )
        return JSONResponse({"ok": True, "removed": removed}, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/appliance/living/voice-enroll")
    async def post_living_voice_enroll(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=524_288)
        return await _acall(service.enroll_living_voice, body)

    @app.post("/internal/v1/appliance/living/voice-check")
    async def post_living_voice_check(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=524_288)
        return await _acall(service.check_living_voice, body)

    @app.post("/internal/v1/appliance/living/wizard-state")
    async def post_living_wizard_state(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.set_onboarding_wizard_state, await _read_json(request))

    @app.post("/internal/v1/appliance/living/smart-home/connect")
    async def post_living_smart_home_connect(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        payload = await _read_json(request)
        if "family_calendar_entity" in payload and (
            request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or request.client is None or request.client.host not in {"127.0.0.1", "::1"}
            or not request.headers.get("origin")
        ):
            raise HTTPException(status_code=403, detail="Kies de gezinsagenda via Eva op deze pc (localhost).")
        return await _acall(service.connect_smart_home, payload)

    @app.post("/internal/v1/appliance/living/modules/{module_id}/toggle")
    async def post_living_module_toggle(request: Request, module_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(
            service.toggle_stage_module,
            module_id,
            body,
            base_origin=_request_origin(request),
        )

    @app.post("/internal/v1/appliance/living/ha-voice/connect")
    async def post_living_ha_voice_connect(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(
            service.connect_ha_hey_eva,
            body,
            base_origin=_request_origin(request),
        )

    @app.get("/internal/v1/appliance/update/status")
    async def get_appliance_update_status(request: Request) -> JSONResponse:
        _require_session(request)
        return await _acall(service.check_appliance_update)

    @app.post("/internal/v1/appliance/update/apply")
    async def post_appliance_update_apply(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        force = False
        try:
            raw_body = await request.body()
            if raw_body and raw_body.strip():
                parsed_body = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed_body, Mapping):
                    force = bool(parsed_body.get("force"))
        except Exception:
            force = False
        try:
            return await _acall(service.apply_appliance_update, force=force)
        except TypeError:
            return await _acall(service.apply_appliance_update)

    @app.get("/internal/v1/appliance/static/{asset_name}")
    def get_dashboard_static_asset(asset_name: str, request: Request) -> Response:
        _require_lan(request)
        if asset_name not in _ALLOWED_DASHBOARD_STATIC:
            raise HTTPException(status_code=404, detail="asset niet gevonden")
        asset_path = _DASHBOARD_STATIC_DIR / asset_name
        if not asset_path.is_file():
            raise HTTPException(status_code=404, detail="asset ontbreekt")
        content = asset_path.read_bytes()
        etag = f'"{hashlib.sha256(content).hexdigest()}"'
        headers = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff", "ETag": etag}
        if _asset_not_modified(request, etag):
            return Response(status_code=304, headers=headers)
        media_type = {
            ".wasm": "application/wasm",
            ".bin": "application/octet-stream",
        }.get(asset_path.suffix, "application/javascript; charset=utf-8")
        return Response(content, media_type=media_type, headers=headers)

    @app.get("/internal/v1/appliance/reality-check")
    def get_appliance_reality_check(request: Request) -> JSONResponse:
        _require_session(request)
        rt_root = getattr(service, "runtime_root", None)
        p = (Path(rt_root) if rt_root is not None else runtime_data_dir()) / "work" / "model-providers" / "live-reality-check.json"
        if p.is_file() and not p.is_symlink():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return JSONResponse(data, headers={"Cache-Control": "no-store"})
            except (OSError, ValueError):
                pass
        return JSONResponse(
            {"contract": "EvaLiveRealityCheck/v1", "available": False, "gates": {}},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/internal/v1/appliance/services/restart")
    async def post_appliance_services_restart(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        force = False
        try:
            raw_body = await request.body()
            if raw_body and raw_body.strip():
                parsed_body = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed_body, Mapping):
                    force = bool(parsed_body.get("force"))
        except Exception:
            force = False
        try:
            return await _acall(service.restart_appliance_services, force=force)
        except TypeError:
            return await _acall(service.restart_appliance_services)

    @app.get("/internal/v1/appliance/ha-voice/eva2_voice.zip")
    def get_eva2_voice_zip(request: Request) -> Response:
        _require_session(request)
        try:
            zip_bytes = service.build_eva2_voice_component_zip()
        except Exception as exc:
            status_code = getattr(exc, "status_code", 500)
            raise HTTPException(status_code=int(status_code), detail=str(exc)) from exc
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                **_SECURITY_HEADERS,
                "Content-Disposition": 'attachment; filename="eva2_voice_home_assistant.zip"',
            },
        )

    @app.post("/internal/v1/appliance/loopback/module-action")
    async def post_loopback_module_action(request: Request) -> JSONResponse:
        host = request.client.host if request.client else ""
        if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
            raise HTTPException(status_code=403, detail="alleen lokaal toegestaan")
        body = await _read_json(request)
        return await _acall(
            service.handle_loopback_module_action,
            body,
            auth_header=request.headers.get("authorization"),
        )

    @app.api_route(
        "/internal/v1/ha-voice/{subpath:path}",
        methods=["GET", "POST"],
    )
    async def proxy_ha_voice(request: Request, subpath: str) -> Response:
        _require_lan(request)
        raw = await request.body()
        if len(raw) > 262_144:
            raise HTTPException(status_code=413, detail="invoer te groot")
        try:
            status_code, resp_headers, body_or_iter = await asyncio.to_thread(
                service.open_ha_voice_stream,
                method=request.method,
                subpath=subpath,
                query=request.url.query,
                headers=dict(request.headers),
                body=raw,
            )
        except Exception as exc:
            err_status = getattr(exc, "status_code", None)
            if isinstance(err_status, int) and 400 <= err_status < 600:
                raise HTTPException(status_code=err_status, detail=str(exc)) from exc
            raise
        if isinstance(body_or_iter, (bytes, bytearray)):
            return Response(content=bytes(body_or_iter), status_code=status_code, headers=resp_headers)
        return StreamingResponse(body_or_iter, status_code=status_code, headers=resp_headers)

    @app.post("/internal/v1/appliance/living/integrations/connect")
    async def post_living_integrations_connect(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.connect_universal_service, await _read_json(request))

    @app.post("/internal/v1/appliance/living/vault-import")
    async def post_living_vault_import(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=2 * 1024 * 1024 + 65_536)
        return await _acall(getattr(service, "import_password_vault"), body)

    def _check_service_guest_unlocked() -> None:
        load_st = getattr(service, "_load_state", None)
        st = load_st() if callable(load_st) else None
        if isinstance(st, Mapping) and bool(st.get("guest_mode_active", False)):
            raise HTTPException(status_code=403, detail="vergrendeld tijdens gast-/visitemodus")

    @app.get("/internal/v1/appliance/living/ha-flows")
    async def get_living_ha_flows(request: Request) -> JSONResponse:
        _require_session(request)
        _check_service_guest_unlocked()
        from eva.operations.ha_headless_pairing import HeadlessHaPairingService

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        return await _acall(HeadlessHaPairingService(rt_root).discover_flows)

    @app.post("/internal/v1/appliance/living/ha-flows/pair")
    async def post_living_ha_flows_pair(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        _check_service_guest_unlocked()
        from eva.operations.ha_headless_pairing import HeadlessHaPairingService

        body = await _read_json(request)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        raw_ui = body.get("user_input")
        try:
            res = await asyncio.to_thread(
                HeadlessHaPairingService(rt_root).start_or_advance_pairing,
                str(body.get("target") or body.get("handler") or ""),
                flow_id=str(body.get("flow_id") or ""),
                user_input=dict(raw_ui) if isinstance(raw_ui, Mapping) else None,
                goal_nl=str(body.get("goal_nl") or ""),
            )
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=403 if isinstance(exc, PermissionError) else 400, detail=str(exc)) from exc
        return JSONResponse(res, headers=_SECURITY_HEADERS)

    @app.get("/kluis-invullen/{token}", response_class=HTMLResponse)
    def get_vault_fill_page(request: Request, token: str) -> HTMLResponse:  # noqa: ARG001
        _require_lan(request)
        from eva.operations.vault_fill_link import VAULT_FILL_PAGE_HTML

        return HTMLResponse(
            VAULT_FILL_PAGE_HTML,
            headers={**_SECURITY_HEADERS, "Referrer-Policy": "no-referrer"},
        )

    @app.get("/internal/v1/appliance/vault-fill/{token}")
    def get_vault_fill_pending(request: Request, token: str) -> JSONResponse:
        _require_lan(request)
        _check_service_guest_unlocked()
        from eva.operations.vault_fill_link import verify_pending_vault_fill_token

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        try:
            pub = verify_pending_vault_fill_token(rt_root, token)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "pending": pub}, headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/vault-fill/{token}")
    async def post_vault_fill_submit(request: Request, token: str) -> JSONResponse:
        _require_lan(request)
        _require_same_origin(request)
        _check_service_guest_unlocked()
        from eva.operations.vault_fill_link import verify_pending_vault_fill_token

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        try:
            pending = verify_pending_vault_fill_token(rt_root, token)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        body = await _read_json(request)
        p_kind = str(pending.get("service_kind") or "rest_api")
        if p_kind == "ha_config_flow":
            raw_fi = body.get("flow_input")
            pinned: dict[str, Any] = {
                "service_id": str(pending["service_id"]),
                "title": str(pending.get("title") or pending["service_id"]),
                "service_kind": "ha_config_flow",
                "auth_mode": "ha_flow",
                "ha_flow_id": str(pending.get("ha_flow_id") or ""),
                "flow_input": dict(raw_fi) if isinstance(raw_fi, Mapping) else {},
                "auto_resume_turn": True,
            }
        else:
            raw_url = str(body.get("base_url") or pending.get("default_url") or "").strip()
            low_u = raw_url.lower()
            if p_kind not in {"smb", "samba"} and (low_u.startswith(("smb://", "cifs://")) or raw_url.startswith("\\\\")):
                raise HTTPException(status_code=400, detail="protocol komt niet overeen met het koppelverzoek")
            if p_kind not in {"ssh", "sftp"} and low_u.startswith(("ssh://", "sftp://")):
                raise HTTPException(status_code=400, detail="protocol komt niet overeen met het koppelverzoek")
            pinned = {
                "service_id": str(pending["service_id"]),
                "title": str(pending.get("title") or pending["service_id"]),
                "service_kind": p_kind,
                "auth_mode": str(pending.get("auth_mode") or "api_key"),
                "base_url": raw_url,
                "request_id": pending.get("request_id"),
                "username": str(body.get("username") or ""),
                "secret": str(body.get("secret") or ""),
                "smtp_url": str(body.get("smtp_url") or ""),
                "also_connect_unifi_pair": False,
                "skip_probe": False,
                "auto_resume_turn": True,
            }
        return await _acall(service.connect_universal_service, pinned)

    @app.post("/internal/v1/appliance/living/integrations/{service_id}/remove")
    async def post_living_integrations_remove(request: Request, service_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.remove_universal_service, service_id)

    @app.post("/internal/v1/appliance/living/capabilities/{capability_id}/remove")
    async def post_living_capability_remove(request: Request, capability_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.delete_custom_capability, capability_id)

    @app.post("/internal/v1/appliance/living/knowledge-bank")
    async def post_living_knowledge_bank_save(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.save_knowledge_bank_entry, await _read_json(request, max_bytes=65_536))

    @app.post("/internal/v1/appliance/living/knowledge-bank/{item_id}/remove")
    async def post_living_knowledge_bank_remove(request: Request, item_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.delete_knowledge_bank_entry, item_id)

    @app.get("/internal/v1/appliance/lan-ca.crt", response_class=PlainTextResponse)
    def get_lan_ca_certificate(request: Request) -> Response:
        _require_lan(request)
        pem = service.get_lan_ca_cert_pem()
        return Response(
            content=pem.encode("utf-8"),
            media_type="application/x-x509-ca-cert",
            headers={
                "Content-Disposition": 'attachment; filename="eva-thuis-ca.crt"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/internal/v1/appliance/living/main-display")
    async def post_living_main_display(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(
            service.save_main_display_config,
            body,
            base_origin=_request_origin(request),
        )

    @app.post("/internal/v1/appliance/living/main-display/wake")
    async def post_living_main_display_wake(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.wake_main_display)

    @app.get("/internal/v1/appliance/wall-dashboard/snapshot")
    async def get_wall_dashboard_snapshot(request: Request) -> JSONResponse:
        _require_session(request)
        notice_local_wake(request)
        bord = request.query_params.get("bord")
        args = {"board_slug": bord} if bord else {}
        if day := request.query_params.get("from"):
            from datetime import date
            try:
                anchor = date.fromisoformat(day)
                if anchor.isoformat() != day or abs((anchor - date.today()).days) > 1830:
                    raise ValueError
            except ValueError:
                raise HTTPException(status_code=400, detail="Ongeldige agendadatum") from None
            args["calendar_from"] = day
        return await _acall(service.wall_dashboard_snapshot, **args)

    @app.get("/internal/v1/appliance/wall-dashboard/live-data")
    async def get_wall_dashboard_live_data(request: Request) -> JSONResponse:
        _require_lan(request)
        from eva.operations.wall_dashboard_boards import verify_live_data_token

        origin = request.headers.get("origin")
        host_hdr = request.headers.get("host")
        same_orig = f"{request.url.scheme}://{host_hdr}" if host_hdr else ""
        if origin is not None and origin not in {"null", same_orig}:
            raise HTTPException(status_code=403, detail="externe herkomst geweigerd")
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        mp_dir = rt_root / "work" / "model-providers"
        tok_ok = verify_live_data_token(mp_dir, request.query_params.get("token"))
        if not tok_ok and not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            raise HTTPException(status_code=401, detail="koppeling of live-token vereist")
        bord = request.query_params.get("bord")
        snap = await asyncio.to_thread(service.wall_dashboard_snapshot, **({"board_slug": bord} if bord else {}))
        safe_feed = {
            "contract": "EvaWallLiveFeed/v1",
            "active_board": snap.get("active_board"),
            "today": snap.get("today"),
            "server_time": snap.get("server_time"),
            "weather": snap.get("weather"),
            "home_assistant": snap.get("home_assistant"),
            "events": (snap.get("events") or [])[:16],
            "boards": snap.get("boards", []),
        }
        hdrs = dict(_SECURITY_HEADERS)
        if tok_ok and origin == "null":
            hdrs["Access-Control-Allow-Origin"] = "null"
            hdrs["Vary"] = "Origin"
        return JSONResponse(safe_feed, headers=hdrs)

    @app.get("/internal/v1/appliance/wall-dashboard/media-art")
    async def get_wall_dashboard_media_art(request: Request) -> Response:
        _require_session(request)
        from eva.operations.wall_dashboard_boards import fetch_ha_media_artwork

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        art = await asyncio.to_thread(fetch_ha_media_artwork, rt_root, request.query_params.get("entity_id") or "")
        if art is None:
            raise HTTPException(status_code=404, detail="geen albumhoes beschikbaar")
        art_hdrs = {
            **_SECURITY_HEADERS,
            "Cache-Control": "private, max-age=30",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
        return Response(content=art[0], media_type=art[1], headers=art_hdrs)

    @app.post("/internal/v1/appliance/wall-dashboard/media-control")
    async def post_wall_dashboard_media_control(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.operations.wall_dashboard_boards import control_ha_media_player

        body = await _read_json(request)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        try:
            await asyncio.to_thread(control_ha_media_player, rt_root, entity_id=str(body.get("entity_id") or ""), action=str(body.get("action") or "play_pause"))
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        bord = str(body.get("board") or "").strip()
        snap = await asyncio.to_thread(service.wall_dashboard_snapshot, **({"board_slug": bord} if bord else {}))
        return JSONResponse({"ok": True, "snapshot": snap}, headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/wall-dashboard/config")
    async def post_wall_dashboard_config(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.update_wall_dashboard_config, await _read_json(request))

    @app.post("/internal/v1/appliance/wall-dashboard/render")
    async def post_wall_render(request: Request) -> JSONResponse:
        from eva.operations.widget_presentation import report

        _require_session(request)
        _require_same_origin(request)
        return await _acall(report, service, await _read_json(request))

    @app.post("/internal/v1/appliance/wall-dashboard/events")
    async def post_wall_dashboard_events(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.mutate_wall_dashboard_event, await _read_json(request))

    @app.post("/internal/v1/appliance/wall-dashboard/ha-toggle")
    async def post_wall_dashboard_ha_toggle(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.toggle_wall_ha_entity, await _read_json(request))

    from eva.adapters.api.wall_media import checked_stream, install_wall_media, visible_overlay
    @app.get("/internal/v1/appliance/wall-dashboard/overlay")
    async def get_wall_dashboard_overlay(request: Request) -> JSONResponse:
        _require_session(request)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        ov = await asyncio.to_thread(visible_overlay, rt_root, service, _require_session, request)
        return JSONResponse({"ok": True, "overlay": ov}, headers={**_SECURITY_HEADERS, "Cache-Control": "no-store"})

    overlay_sse_active = 0
    overlay_sse_max = 16

    @app.get("/internal/v1/appliance/wall-dashboard/overlay/events")
    async def stream_wall_dashboard_overlay_events(request: Request) -> StreamingResponse:
        nonlocal overlay_sse_active
        _require_session(request)
        if overlay_sse_active >= overlay_sse_max:
            raise HTTPException(status_code=503, detail="Maximaal aantal gelijktijdige overlay-streams bereikt")
        overlay_sse_active += 1
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())

        async def _sse():
            nonlocal overlay_sse_active
            last_sig = "__init__"
            idle_ticks = 0
            max_ticks = 50  # ~20s bounded lifetime so EventSource reconnects cleanly & never blocks shutdown
            try:
                yield b"retry: 1000\n\n"
                for _ in range(max_ticks):
                    if await request.is_disconnected():
                        break
                    ov = await asyncio.to_thread(visible_overlay, rt_root, service, _require_session, request)
                    sig = f"{ov.get('overlay_id')}:{ov.get('kind')}" if isinstance(ov, dict) else "none"
                    if sig != last_sig:
                        last_sig = sig
                        idle_ticks = 0
                        payload = json.dumps({"overlay": ov}, ensure_ascii=False, separators=(",", ":"))
                        yield f"event: overlay\ndata: {payload}\n\n".encode("utf-8")
                    else:
                        idle_ticks += 1
                        if idle_ticks >= 30:
                            idle_ticks = 0
                            yield b": keepalive\n\n"
                    await asyncio.sleep(0.4)
            except asyncio.CancelledError:
                return
            finally:
                overlay_sse_active = max(0, overlay_sse_active - 1)

        sse_hdrs = {
            **_SECURITY_HEADERS,
            "Cache-Control": "no-store, no-cache",
            "X-Accel-Buffering": "no",
        }
        return StreamingResponse(_sse(), media_type="text/event-stream", headers=sse_hdrs)

    @app.post("/internal/v1/appliance/wall-dashboard/overlay/dismiss")
    async def post_wall_dashboard_overlay_dismiss(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.operations.wall_overlay import dismiss_wall_overlay

        body = await _read_json(request, max_bytes=4096)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        try:
            res = await asyncio.to_thread(dismiss_wall_overlay, rt_root, overlay_id=str(body.get("overlay_id") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(res, headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/wall-dashboard/proactive/action")
    async def post_wall_dashboard_proactive_action(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.bootstrap.calm_escalation_runtime import (
            handle_wall_proactive_action_cross_process,
        )

        body = await _read_json(request, max_bytes=4096)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        mp_fn = getattr(service, "_model_providers_dir", None)
        mp_dir = Path(str(mp_fn())) if callable(mp_fn) else (rt_root / "work" / "model-providers")
        res = await asyncio.to_thread(
            handle_wall_proactive_action_cross_process,
            runtime_root=rt_root,
            mp_dir=mp_dir,
            notification_id=str(body.get("notification_id") or ""),
            action=str(body.get("action") or ""),
        )
        return JSONResponse(res, status_code=200 if res.get("ok") else 400, headers=_SECURITY_HEADERS)

    camera = install_wall_media(app, service, _require_session, _require_same_origin, _read_json, runtime_data_dir)

    @app.get("/internal/v1/appliance/wall-dashboard/camera-stream")
    async def get_wall_dashboard_camera_stream(request: Request) -> StreamingResponse:
        _require_session(request)
        from eva.operations.wall_overlay import open_ha_camera_mjpeg_stream
        root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        key = request.query_params.get("ovl")
        entity = await asyncio.to_thread(camera, root, service, key, request)
        if entity != request.query_params.get("entity_id"):
            raise HTTPException(403)
        try:
            mime, chunks = await open_ha_camera_mjpeg_stream(root, entity_id=entity)
        except (RuntimeError, ValueError, OSError):
            raise HTTPException(503, detail="Camera niet beschikbaar") from None
        return StreamingResponse(checked_stream(chunks, root, service, key, _require_session, request), media_type=mime,
                                 headers={**_SECURITY_HEADERS, "X-Accel-Buffering": "no"})

    @app.post("/internal/v1/appliance/living/vision-look")
    async def post_living_vision_look(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=4 * 1024 * 1024)
        return await _acall(service.handle_vision_look, body)

    @app.post("/internal/v1/appliance/living/memory-sync")
    async def post_living_memory_sync(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        await _read_json(request, max_bytes=16_384)
        if session_id := request.headers.get("X-Eva-End-Speaker-Turn"):
            from eva.operations.voice_speaker_routing import finish_speaker_turn
            finish_speaker_turn(service, session_id, input_id=request.headers.get("X-Eva-End-Speaker-Input"))
        return await _acall(service.record_stage_activity)

    @app.post("/internal/v1/appliance/living/realtime/config")
    async def post_living_realtime_config(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.save_realtime_voice_preference, await _read_json(request))

    async def _pocket_question(request: Request, *, begin: bool) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        if request.url.scheme != "https":
            raise HTTPException(status_code=403, detail="Pocket-bevestiging vereist HTTPS")
        # No body, query parameter, or device ID is authority. Require an
        # explicit same-origin Origin header for the state-changing request.
        if begin:
            if not request.headers.get("origin") or not request.headers.get("host"):
                raise HTTPException(status_code=403, detail="herkomst geweigerd")
            if await _read_json(request, max_bytes=1024):
                raise HTTPException(status_code=400, detail="Geen Pocket-invoer verwacht")
        if pocket_approval is None:
            return JSONResponse({"state": "unavailable"}, status_code=503, headers=_SECURITY_HEADERS)
        try:
            action = pocket_approval.begin if begin else pocket_approval.status
            payload = await asyncio.to_thread(action, request.cookies.get(_SESSION_COOKIE))
        except PocketBrowserRejected as error:
            return JSONResponse({"state": error.state}, status_code=error.status_code, headers=_SECURITY_HEADERS)
        return JSONResponse(payload, status_code=201 if begin else 200, headers=_SECURITY_HEADERS)

    @app.get("/internal/v1/appliance/pocket/private")
    async def get_pocket_private(request: Request) -> JSONResponse:
        return await _pocket_question(request, begin=False)

    @app.post("/internal/v1/appliance/pocket/private")
    async def post_pocket_private(request: Request) -> JSONResponse:
        return await _pocket_question(request, begin=True)

    @app.post("/internal/v1/appliance/living/realtime/core/webrtc")
    @app.post("/internal/v1/appliance/living/realtime/webrtc")
    async def post_living_realtime_webrtc(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=262_144)
        pocket_cookie = (
            request.cookies.get(_SESSION_COOKIE)
            if pocket_approval is not None and request.url.scheme == "https"
            and request.headers.get("origin") and request.headers.get("host") else None
        )
        if not request.url.path.endswith("/core/webrtc") and body.get("core_voice") != 1:
            raise HTTPException(status_code=409, detail="Vernieuw het scherm voor de verbinding met Eva.")
        body["core_voice"] = 1
        result = await _acall(
            service.start_realtime_webrtc_session,
            body,
            base_origin=_request_origin(request),
            **({"private_pocket_cookie": pocket_cookie} if pocket_cookie else {}),
        )

        media = json.loads(bytes(result.body))
        expected = "input" if body.get("for_live_call") else "render" if body.get("media") == "render" else "script"
        if (media.get("media") != expected or not media.get("session_id")
                or (expected == "input" and not media.get("turn_token"))):
            raise HTTPException(status_code=409, detail="Deze spraaksessie heeft geen verbinding met Eva.")
        return result

    @app.post("/internal/v1/appliance/living/realtime/prepare-audio")
    async def post_living_realtime_preview_audio(request: Request) -> JSONResponse:
        from eva.operations.voice_core_session import prepare_voice_audio
        _require_session(request)
        _require_same_origin(request)
        return await _acall(prepare_voice_audio, service, await _read_json(request, max_bytes=174_080))

    @app.post("/internal/v1/appliance/living/realtime/prepare")
    async def post_living_realtime_prepare(request: Request) -> JSONResponse:
        from eva.operations.voice_core_session import prepare_voice_turn
        _require_session(request)
        _require_same_origin(request)
        return await _acall(prepare_voice_turn, service, await _read_json(request))

    @app.post("/internal/v1/appliance/living/realtime/turn")
    async def post_living_realtime_turn(request: Request) -> Response:
        from eva.adapters.api.wall_media import submit_wall_turn
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        if "speech_for" not in body:
            return await _acall(submit_wall_turn, service, body, request, _require_session)
        from eva.operations.display_speech import speak
        def permitted():
            return service.is_paired_session(request.cookies.get(_SESSION_COOKIE))
        result = await _dispatch(speak, service, body, permitted=permitted)
        if isinstance(result, StreamingResponse):
            return result
        return JSONResponse(result, headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/living/realtime/stop")
    async def post_living_realtime_stop(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        health = _wall_call_health(body.pop("wall_health", None))
        result = await _acall(service.stop_realtime_voice_session, body)
        if health:
            print(f"Eva wall call closed {health}", flush=True)
        return result

    install_wall_wake(app, service, _require_session, _require_same_origin, _read_json, _acall)

    @app.post("/internal/v1/appliance/living/stt")
    async def post_living_stt(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=900_000)
        return await _acall(service.transcribe_speech_audio, body)

    @app.post("/internal/v1/appliance/living/proactive/poll")
    async def post_living_proactive_poll(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=32_768)
        return await _acall(service.poll_proactive_stage_messages, body)

    @app.post("/internal/v1/appliance/living/spatial-cards/{card_id}/toggle")
    async def post_living_spatial_card_toggle(request: Request, card_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(
            service.toggle_stage_spatial_card_item,
            card_id,
            body,
            base_origin=_request_origin(request),
        )

    @app.post("/internal/v1/appliance/living/spatial-cards/{card_id}/dismiss")
    async def post_living_spatial_card_dismiss(request: Request, card_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(
            service.dismiss_stage_spatial_card,
            card_id,
            base_origin=_request_origin(request),
        )

    @app.post("/internal/v1/appliance/living/family-board")
    async def post_living_family_board(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(
            service.mutate_stage_family_board,
            body,
            base_origin=_request_origin(request),
        )

    @app.post("/internal/v1/appliance/living/jarvis-action/{action_id}")
    async def post_living_jarvis_action(request: Request, action_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(
            service.decide_stage_jarvis_action,
            action_id,
            body,
            base_origin=_request_origin(request),
        )

    @app.get("/creaties/{slug}")
    async def get_living_creation_artifact(request: Request, slug: str) -> Response:
        _require_session(request)
        want_dl = request.query_params.get("download") == "1"
        serve_fn = getattr(service, "serve_creation_artifact")
        try:
            try:
                raw_bytes, media_type, filename = await asyncio.to_thread(
                    serve_fn, slug, inject_live_token=not want_dl
                )
            except TypeError:
                raw_bytes, media_type, filename = await asyncio.to_thread(serve_fn, slug)
        except Exception as exc:
            st_code = getattr(exc, "status_code", 404)
            raise HTTPException(status_code=int(st_code), detail=str(exc)) from exc
        force_dl = want_dl or media_type.startswith(("text/csv", "text/x-python"))
        hdrs: dict[str, str] = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if force_dl:
            safe_fn = re.sub(r'[^A-Za-z0-9._-]+', '_', filename) or "eva-creatie"
            hdrs["Content-Disposition"] = f'attachment; filename="{safe_fn}"'
        elif media_type.startswith("text/html"):
            hdrs["Content-Security-Policy"] = (
                "sandbox allow-scripts allow-forms allow-downloads; "
                "default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "img-src 'self' data: blob:; font-src data:; frame-ancestors 'self';"
            )
        return Response(content=raw_bytes, media_type=media_type, headers=hdrs)

    @app.post("/internal/v1/appliance/living/creations/{slug}/dismiss")
    async def post_living_creation_dismiss(request: Request, slug: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(
            service.dismiss_stage_creation,
            slug,
            base_origin=_request_origin(request),
        )

    @app.get("/internal/v1/appliance/living/browser-shot")
    async def get_living_browser_screenshot(request: Request) -> Response:
        _require_session(request)
        try:
            jpg_bytes = await asyncio.to_thread(service.read_stage_browser_screenshot)
        except Exception as exc:
            st_code = getattr(exc, "status_code", 404)
            raise HTTPException(status_code=int(st_code), detail=str(exc)) from exc
        return Response(
            content=jpg_bytes,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/appliance/living/autonomy/pulse")
    async def post_living_autonomy_pulse(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=16_384)
        return await _acall(
            service.run_autonomous_mind_cycle,
            body,
            base_origin=_request_origin(request),
        )

    @app.post("/internal/v1/appliance/living/tasks/clear")
    async def post_living_tasks_clear(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.clear_stage_tasks, base_origin=_request_origin(request))

    @app.post("/internal/v1/appliance/living/fast-action")
    async def post_living_fast_action(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=65_536)
        return await _acall(service.execute_fast_action, body, base_origin=_request_origin(request))

    @app.get("/internal/v1/appliance/living/sleep-consolidation")
    def get_living_sleep_consolidation(request: Request) -> JSONResponse:
        _require_session(request)
        from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        return _call(SleepTimeConsolidator(rt_root).status)

    @app.post("/internal/v1/appliance/living/sleep-consolidation/run")
    async def post_living_sleep_consolidation_run(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        return await _acall(SleepTimeConsolidator(rt_root).run_consolidation, manual=True)

    @app.post("/internal/v1/appliance/living/turn-stream")
    async def post_living_turn_stream(request: Request) -> StreamingResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=524_288)
        stream = service.stream_living_turn_ndjson(body, base_origin=_request_origin(request))
        return StreamingResponse(
            stream,
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.websocket("/internal/v1/appliance/living/realtime/wall-live")
    async def ws_wall_trial(websocket: WebSocket) -> None:
        from eva.operations.wall_gemini import wall_live
        cookie = websocket.cookies.get(_SESSION_COOKIE)
        host = websocket.headers.get("host")
        client_id = websocket.query_params.get("client_id", "")
        def permitted():
            return service.is_paired_session(cookie)
        if (not host or websocket.url.scheme != "wss" or websocket.headers.get("origin") != f"https://{host}"
                or not service.client_permitted(websocket.client.host if websocket.client else None)
                or not permitted() or not re.fullmatch(r"display_[a-zA-Z0-9_-]{1,56}", client_id)):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        try:
            await wall_live(service, websocket, client_id, permitted)
        except WebSocketDisconnect:
            return
        except Exception as exc:
            print("Eva wall Gemini stopped", type(exc).__name__, flush=True)
        finally:
            try:
                await websocket.close()
            except (RuntimeError, WebSocketDisconnect):
                pass

    @app.websocket("/internal/v1/appliance/living/realtime/gemini-ws")
    async def ws_living_gemini_live(websocket: WebSocket) -> None:
        host = websocket.client.host if websocket.client else None
        if not service.client_permitted(host):
            await websocket.close(code=1008)
            return
        if not service.is_paired_session(websocket.cookies.get(_SESSION_COOKIE)):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        model = str(websocket.query_params.get("model") or "gemini-3.8-live")
        voice = str(websocket.query_params.get("voice") or "Aoede")
        host_hdr = websocket.headers.get("host") or "127.0.0.1:8765"
        scheme = "https" if websocket.url.scheme in {"wss", "https"} else "http"
        try:
            await service.bridge_gemini_live_websocket(
                websocket,
                model=model,
                voice=voice,
                base_origin=f"{scheme}://{host_hdr}",
            )
        except WebSocketDisconnect:
            pass
        finally:
            try:
                await websocket.close()
            except Exception:
                pass

    @app.get("/welkom/{token}", response_class=HTMLResponse)
    def get_member_welcome_page(request: Request, token: str) -> HTMLResponse:
        _require_lan(request)
        try:
            service.get_member_welcome(token)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 404)
            msg = str(exc) if isinstance(status_code, int) else "Deze welkomstlink is niet geldig."
            err_html = (
                "<!doctype html><html lang='nl'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Eva · Welkom</title></head>"
                "<body style='background:#050914;color:#f8fafc;font-family:system-ui,sans-serif;"
                "display:grid;place-items:center;min-height:100vh;margin:0;padding:24px;text-align:center'>"
                f"<div><h2>Uitnodiging niet geldig</h2><p style='color:#94a3b8'>{html.escape(msg)}</p></div></body></html>"
            )
            return HTMLResponse(err_html, status_code=int(status_code), headers=_STAGE_SECURITY_HEADERS)
        resp = HTMLResponse(MEMBER_WELCOME_HTML, headers=_STAGE_SECURITY_HEADERS)
        resp.set_cookie(
            key=_WELCOME_COOKIE,
            value="1",
            max_age=3600,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return resp

    @app.get("/internal/v1/appliance/welcome/{token}")
    def get_member_welcome_api(request: Request, token: str) -> JSONResponse:
        _require_lan(request)
        return _call(service.get_member_welcome, token)

    @app.post("/internal/v1/appliance/welcome/{token}/complete")
    async def post_member_welcome_complete(request: Request, token: str) -> JSONResponse:
        _require_lan(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=524_288)
        return await _acall(
            service.complete_member_welcome,
            token,
            body,
            base_origin=_request_origin(request),
        )

    async def _proxy_dashboard(request: Request) -> Response:
        _require_lan(request)
        is_owner = service.is_paired_session(request.cookies.get(_SESSION_COOKIE))
        path = request.url.path
        if is_private_work_path(path):
            raise HTTPException(403, "Privé-opdrachten vereisen het lokale eigenaarsdashboard")
        can_show_recovery = (
            is_owner and request.method == "GET" and path in DASHBOARD_DOCUMENT_PATHS
            and requests_html_document(
                request.headers.get("accept", ""), request.headers.get("sec-fetch-dest", ""),
            )
        )

        def _offline_document() -> HTMLResponse:
            return HTMLResponse(recovery_html(unavailable=True), status_code=503, headers={**_SECURITY_HEADERS, "Retry-After": "5"})
        is_holostage_subpath = path == "/internal/v1/dashboard/holostage" or path.startswith(
            "/internal/v1/dashboard/holostage/"
        )
        # Unify owner HoloStage navigation: redirect legacy `/internal/v1/dashboard/holostage` cockpit, pocket & kiosk straight to `/`!
        req_mode = request.query_params.get("mode", "cockpit")
        if (
            request.method == "GET"
            and path in {"/internal/v1/dashboard/holostage", "/internal/v1/dashboard/holostage/"}
            and is_owner
            and req_mode in {"", "cockpit", "pocket", "unifi_screen"}
        ):
            target_url = "/?pocket=1" if req_mode == "pocket" else ("/?kiosk=1" if req_mode == "unifi_screen" else "/")
            return RedirectResponse(url=target_url, status_code=302, headers=_SECURITY_HEADERS)
        # Serve warm Dutch neural voice (`nl-NL-FennaNeural`) for paired HoloStage Pocket / TV Cast speech too!
        if (
            request.method == "POST"
            and path == "/internal/v1/dashboard/holostage/speech-audio"
            and (is_owner or bool(request.cookies.get("eva_holostage_session")))
        ):
            _require_same_origin(request)
            body_sp = await _read_json(request, max_bytes=16_384)
            synth = await asyncio.to_thread(
                service.synthesize_living_speech, str(body_sp.get("text") or "")
            )
            if synth is not None:
                audio_bytes, media_type = synth
                return Response(
                    content=audio_bytes,
                    media_type=media_type,
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                )
        if not is_owner and not is_holostage_subpath:
            if request.method == "GET" and path in DASHBOARD_DOCUMENT_PATHS:
                return RedirectResponse(url="/pair", status_code=302, headers=_SECURITY_HEADERS)
            raise HTTPException(status_code=401, detail="koppeling vereist")
        if request.method not in {"GET", "HEAD"}:
            _require_same_origin(request)
        if path.rstrip("/") == "/internal/v1/dashboard/conversation/remember-voice":
            raise HTTPException(status_code=410, detail="Ongebonden spraakgeheugen is uitgefaseerd")
        raw = await request.body()
        if len(raw) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="invoer te groot")
        try:
            status_code, resp_headers, body_or_iter = await asyncio.to_thread(
                service.open_dashboard_stream,
                method=request.method,
                path=path,
                query=request.url.query,
                headers=dict(request.headers),
                body=raw,
                owner_authenticated=is_owner,
            )
        except Exception as exc:
            err_status = getattr(exc, "status_code", None)
            if can_show_recovery and err_status in {502, 503, 504}:
                return _offline_document()
            if isinstance(err_status, int) and 400 <= err_status < 600:
                raise HTTPException(status_code=err_status, detail=str(exc)) from exc
            raise
        if isinstance(body_or_iter, (bytes, bytearray)):
            if can_show_recovery and status_code in {502, 503, 504}:
                return _offline_document()
            return Response(content=bytes(body_or_iter), status_code=status_code, headers=resp_headers)
        return StreamingResponse(body_or_iter, status_code=status_code, headers=resp_headers)

    @app.api_route(
        "/internal/v1/dashboard",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
    )
    async def proxy_dashboard_root(request: Request) -> Response:
        return await _proxy_dashboard(request)

    @app.api_route(
        "/internal/v1/dashboard/{subpath:path}",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
    )
    async def proxy_dashboard_subpath(request: Request, subpath: str) -> Response:  # noqa: ARG001
        return await _proxy_dashboard(request)

    return app


__all__ = ["create_appliance_wizard_app"]

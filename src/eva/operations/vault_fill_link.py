"""Single-use LAN encrypted `/kluis-invullen/vlt_...` token & page helpers (#195).

Allows an owner talking to Eva on Telegram (or any camera-less/headless channel) to tap a
1-time 10-minute home-LAN link and submit credentials or confirm a physical button press
directly into `PreLlmCredentialVault` / Home Assistant Config Flow without full session elevation
and without raw tokens or secrets ever touching LLM prompts or conversation storage.
"""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
import re
import secrets
import time
from typing import Any

from eva.operations.ha_headless_pairing import is_headless_ha_blocked
from eva.operations.mcp_plugins.common import private_file_lock, read_private_json, write_private_json

_VAULT_FILL_TOKEN_RE = re.compile(r"^vlt_[A-Za-z0-9_-]{24,64}$")
VAULT_FILL_TOKEN_INLINE_RE = re.compile(r"vlt_[A-Za-z0-9_-]{16,80}")


def mint_pending_vault_fill_link(runtime_root: Path, *, base_origin: str, expected_request_id: str | None = None) -> str | None:
    """Create a 1-time 10-minute LAN URL `/kluis-invullen/vlt_...` scoped to the active pending connection."""
    rt = Path(runtime_root)
    if is_headless_ha_blocked(rt):
        return None
    pending_file = rt / "work" / "model-providers" / "pending-connection.json"
    with private_file_lock(pending_file.with_name("connection-transaction")):
        data = read_private_json(pending_file, {})
        if not isinstance(data, dict) or not data.get("service_id"):
            return None
        if expected_request_id is not None and (not expected_request_id or data.get("request_id") != expected_request_id):
            return None
        exp = data.get("expires_epoch")
        now_i = int(time.time())
        if not isinstance(exp, int) or exp <= now_i:
            return None
        raw_tok = "vlt_" + secrets.token_urlsafe(24)
        data["fill_token_sha256"] = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
        data["fill_attempts"] = 0
        if not data.get("request_id"):
            data["expires_epoch"] = min(max(exp, now_i + 600), now_i + 900)
        write_private_json(pending_file, data)
        return f"{base_origin.rstrip('/')}/kluis-invullen/{raw_tok}"


def verify_pending_vault_fill_token(runtime_root: Path, token: str) -> dict[str, Any]:
    """Validate a single-use `vlt_...` token against `pending-connection.json` in constant time."""
    rt = Path(runtime_root)
    if is_headless_ha_blocked(rt):
        raise PermissionError("Kluis-invullink is vergrendeld tijdens gast-/visitemodus")
    clean = str(token or "").strip()
    if not _VAULT_FILL_TOKEN_RE.fullmatch(clean):
        raise PermissionError("Deze eenmalige kluis-link is ongeldig of verlopen")
    pending_file = rt / "work" / "model-providers" / "pending-connection.json"
    with private_file_lock(pending_file.with_name("connection-transaction")):
        data = read_private_json(pending_file, {})
        if not isinstance(data, dict) or not data.get("service_id"):
            raise PermissionError("Er staat geen openstaand koppelverzoek meer klaar")
        exp = data.get("expires_epoch")
        if not isinstance(exp, int) or exp <= int(time.time()):
            pending_file.unlink(missing_ok=True)
            raise PermissionError("Deze eenmalige kluis-link is verlopen")
        expected_sha = str(data.get("fill_token_sha256") or "")
        attempts = int(data.get("fill_attempts") or 0)
        if not expected_sha or attempts >= 5:
            raise PermissionError("Deze eenmalige kluis-link is niet meer geldig")
        supplied_sha = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(supplied_sha, expected_sha):
            data["fill_attempts"] = attempts + 1
            write_private_json(pending_file, data)
            raise PermissionError("Deze eenmalige kluis-link is ongeldig")
        return {k: v for k, v in data.items() if k not in {"fill_token_sha256", "fill_attempts"}}


VAULT_FILL_PAGE_HTML = """<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Eva · Versleuteld Kluis-Invulvak</title>
<style>
  :root{color-scheme:dark;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  body{margin:0;min-height:100vh;display:grid;place-items:center;background:#060f1a;color:#eef6ff;padding:1.25rem}
  main{max-width:460px;width:100%;background:#0f2135;border:1px solid #2b4c6b;border-radius:20px;padding:1.65rem;box-shadow:0 24px 60px rgba(0,0,0,.5)}
  .badge{display:inline-block;padding:.25rem .65rem;border-radius:999px;background:#103a2d;color:#6ee7b7;font-size:.78rem;font-weight:700;margin-bottom:.65rem}
  h1{margin:.15rem 0 .45rem;font-size:1.35rem}
  p{color:#9fb9d0;line-height:1.45;font-size:.92rem;margin:.35rem 0 .9rem}
  .field{margin-bottom:.85rem}
  label{display:block;font-weight:600;font-size:.86rem;margin-bottom:.3rem;color:#d6e9fb}
  .chk-lbl{display:flex;align-items:center;gap:.55rem;cursor:pointer}
  input[type=text],input[type=password],input[type=number],select{box-sizing:border-box;width:100%;padding:.72rem .85rem;border-radius:10px;border:1px solid #3c5f80;background:#071320;color:#fff;font:inherit}
  button{width:100%;margin-top:.5rem;padding:.82rem 1rem;border:0;border-radius:11px;background:#36be86;color:#042014;font-weight:700;font-size:.98rem;cursor:pointer}
  button:disabled{opacity:.5;cursor:not-allowed}
  #st-msg{margin-top:.85rem;font-size:.9rem;line-height:1.45;min-height:1.3rem;color:#9ff7cf}
  #st-msg.err{color:#ff8e8e}
</style>
</head>
<body>
<main>
  <span class="badge">🔐 AES-256 KLUIS · BUITEN AI-MODEL OM</span>
  <h1 id="vf-title">Koppeling laden…</h1>
  <p id="vf-instr">Even geduld, het eenmalige koppelverzoek wordt gecontroleerd.</p>
  <form id="vf-form" hidden>
    <div id="vf-fields"></div>
    <button id="vf-submit" type="submit">🔐 Versleutel &amp; Rond Opdracht Af</button>
  </form>
  <div id="st-msg" role="status"></div>
</main>
<script>
(() => {
  const tok = decodeURIComponent(location.pathname.split('/').pop() || '').trim();
  const $ = (id) => document.getElementById(id);
  let reqDoc = null;

  function renderFields(doc) {
    $('vf-title').textContent = doc.title || doc.service_id || 'Koppeling';
    $('vf-instr').textContent = doc.instructions_nl || 'Vul de gegevens hieronder veilig in.';
    const box = $('vf-fields');
    box.replaceChildren();
    if (doc.service_kind === 'ha_config_flow') {
      $('vf-submit').textContent = doc.button_only ? (doc.button_label_nl || '🔘 Bevestig & Koppel nu') : '🔐 Koppel nu';
      if (!doc.button_only) {
        (doc.flow_fields || []).forEach(f => {
          const wrap = document.createElement('div'); wrap.className = 'field';
          if (f.input_type === 'boolean') {
            const lbl = document.createElement('label'); lbl.className = 'chk-lbl';
            const cb = document.createElement('input'); cb.type = 'checkbox'; cb.checked = Boolean(f.default);
            cb.dataset.flowKey = String(f.name || ''); cb.dataset.flowType = 'boolean';
            lbl.append(cb, document.createTextNode(String(f.label_nl || f.name || '')));
            wrap.appendChild(lbl);
          } else if (f.input_type === 'select' && Array.isArray(f.options) && f.options.length) {
            const lbl = document.createElement('label'); lbl.textContent = String(f.label_nl || f.name || '');
            const sel = document.createElement('select'); sel.dataset.flowKey = String(f.name || '');
            f.options.forEach(o => {
              const opt = document.createElement('option'); opt.value = String(o.value ?? ''); opt.textContent = String(o.label ?? o.value ?? '');
              sel.appendChild(opt);
            });
            wrap.append(lbl, sel);
          } else {
            const lbl = document.createElement('label'); lbl.textContent = String(f.label_nl || f.name || '');
            const inp = document.createElement('input');
            inp.type = f.input_type === 'password' ? 'password' : (f.input_type === 'number' ? 'number' : 'text');
            if (f.input_type === 'number') inp.step = 'any';
            inp.dataset.flowKey = String(f.name || ''); inp.dataset.flowType = String(f.value_type || f.input_type || 'text');
            inp.value = String(f.default ?? ''); inp.required = Boolean(f.required); inp.autocomplete = 'off';
            wrap.append(lbl, inp);
          }
          box.appendChild(wrap);
        });
      }
    } else {
      $('vf-submit').textContent = '🔐 Versleutel & Rond Opdracht Af';
      const mkField = (id, labelTxt, type, val, req, auto) => {
        const w = document.createElement('div'); w.className = 'field';
        const l = document.createElement('label'); l.setAttribute('for', id); l.textContent = labelTxt;
        const i = document.createElement('input'); i.id = id; i.type = type; i.value = val; i.required = req; i.autocomplete = auto;
        w.append(l, i); box.appendChild(w);
      };
      mkField('vf-url', 'Adres / Server-URL', 'text', String(doc.default_url || ''), true, 'off');
      mkField('vf-user', 'Gebruikersnaam / E-mail (optioneel)', 'text', '', false, 'off');
      mkField('vf-sec', 'Wachtwoord / API-sleutel / Code', 'password', '', doc.auth_mode !== 'ics_url', 'new-password');
    }
    $('vf-form').hidden = false;
  }

  async function loadReq() {
    const r = await fetch('/internal/v1/appliance/vault-fill/' + encodeURIComponent(tok), {cache:'no-store'});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      $('vf-title').textContent = 'Link verlopen of al gebruikt';
      $('vf-instr').textContent = d.detail || 'Vraag Eva om een nieuw koppelvak te openen.';
      return;
    }
    reqDoc = d.pending;
    renderFields(reqDoc);
  }

  $('vf-form').onsubmit = async (ev) => {
    ev.preventDefault();
    const btn = $('vf-submit'); const msg = $('st-msg');
    btn.disabled = true; msg.className = ''; msg.textContent = '⏳ Versleutelen in Kluis & koppeling afronden…';
    const payload = {};
    if (reqDoc.service_kind === 'ha_config_flow') {
      const fi = {};
      document.querySelectorAll('[data-flow-key]').forEach(el => {
        const k = el.dataset.flowKey;
        if (!k) return;
        fi[k] = el.type === 'checkbox' ? el.checked : el.value;
      });
      payload.flow_input = fi;
    } else {
      payload.base_url = $('vf-url').value.trim();
      payload.username = $('vf-user').value.trim();
      payload.secret = $('vf-sec').value;
    }
    try {
      const r = await fetch('/internal/v1/appliance/vault-fill/' + encodeURIComponent(tok), {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) { msg.className = 'err'; msg.textContent = d.detail || 'Koppelen mislukt.'; btn.disabled = false; return; }
      if ($('vf-sec')) $('vf-sec').value = '';
      if (d.status === 'awaiting_physical_button' || d.status === 'awaiting_screen_input') {
        if (d.pending_request) { reqDoc = d.pending_request; renderFields(reqDoc); }
        msg.className = 'err'; msg.textContent = d.detail || 'Nog één stap nodig — bevestig hierboven.';
        btn.disabled = false; return;
      }
      $('vf-form').hidden = true;
      msg.textContent = '✅ ' + (d.detail || 'Veilig opgeslagen!') + (d.resumed_reply ? (' — ' + d.resumed_reply) : '');
    } catch (_e) {
      msg.className = 'err'; msg.textContent = 'Verbinding met Eva op je thuisnetwerk mislukt.'; btn.disabled = false;
    }
  };
  loadReq().catch(() => { $('vf-title').textContent = 'Verbinding mislukt'; });
})();
</script>
</body>
</html>"""

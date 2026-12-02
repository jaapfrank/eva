"""SSRF-safe Deep Web Reader (`lees_webpagina_diep`) & Headless Chromium Browser (`bestuur_echte_browser`)."""

from __future__ import annotations

import html
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
from typing import Any, Mapping
from urllib.parse import urljoin, urlsplit

from eva.operations.mcp_plugins.common import atomic_write_private_blob, read_private_json, utc_now_iso, write_private_json

_PLAYWRIGHT_RUNNER = r"""
import ipaddress, json, socket, sys
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

req = json.loads(sys.stdin.read())
actie, target_url, doel, invoer = req["actie"], req["url"], req["doel"], req["invoer"]
ha_origin, ha_token = req.get("ha_origin") or "", req.get("ha_token") or ""

def is_safe_url(u):
    p = urlsplit(u)
    if ha_origin:
        hp = urlsplit(ha_origin)
        if p.scheme in ("http", "https", "ws", "wss") and p.hostname and hp.hostname:
            if p.hostname.lower() == hp.hostname.lower() and (p.port or (443 if p.scheme in ("https", "wss") else 80)) == (hp.port or (443 if hp.scheme == "https" else 80)):
                return True
    if p.scheme not in ("https", "http") or not p.hostname or p.hostname.lower() == "localhost" or p.hostname.lower().endswith((".local", ".internal", ".lan")):
        return False
    try:
        return all(ipaddress.ip_address(i[4][0]).is_global and not ipaddress.ip_address(i[4][0]).is_private for i in socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80), proto=socket.IPPROTO_TCP))
    except Exception:
        return False

with sync_playwright() as pw:
    ctx = pw.chromium.launch_persistent_context(req["profile_dir"], headless=True, viewport={"width": 1280, "height": 800}, locale="nl-NL", timezone_id="Europe/Amsterdam")
    try:
        if ha_origin and ha_token:
            tok_p = json.dumps({"hassUrl": ha_origin, "clientId": ha_origin + "/", "access_token": ha_token, "token_type": "Bearer", "refresh_token": "", "expires_in": 315360000, "expires": 4999999999000})
            ctx.add_init_script(f"try {{ if (location.origin === {ha_origin!r}) localStorage.setItem('hassTokens', {tok_p!r}); }} catch (_e) {{}}")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(11000)
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(("data:", "blob:", "about:")) or is_safe_url(r.request.url) else r.abort())
        if req["force_goto"] or page.url in ("", "about:blank"):
            page.goto(target_url, wait_until="domcontentloaded", timeout=12000)
            page.wait_for_timeout(1100)
        probe = ((page.title() or "") + " " + (page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 1200)") or "")).lower()
        if any(k in probe for k in ("verify you are human", "cloudflare turnstile", "recaptcha", "hcaptcha", "bevestig dat u een mens bent")):
            page.screenshot(path=req["shot_path"], type="jpeg", quality=78)
            print(json.dumps({"ok": False, "status": "captcha_blocked", "url": page.url, "title": page.title() or target_url, "message_nl": "Website toont een anti-bot controle; ik omzeil die nooit."}))
            sys.exit(0)
        if actie == "typ_en_zoek" and invoer:
            loc = next((c.first for c in ([page.get_by_placeholder(doel), page.get_by_label(doel), page.locator(doel)] if doel else []) if c.count() > 0 and c.first.is_visible()), None) or page.locator("input[type='search'], input[name*='q'], input[type='text'], textarea").first
            loc.click(timeout=4500); loc.fill(invoer, timeout=4500); loc.press("Enter"); page.wait_for_timeout(1500)
        elif actie == "klik_en_lees" and doel:
            loc = next((c.first for c in (page.get_by_role("button", name=doel), page.get_by_role("link", name=doel), page.get_by_text(doel, exact=False), page.locator(doel)) if c.count() > 0 and c.first.is_visible()), None)
            if loc is None:
                raise RuntimeError(f"Geen zichtbaar element gevonden voor '{doel}'")
            loc.click(timeout=4500); page.wait_for_timeout(1400)
        page.screenshot(path=req["shot_path"], type="jpeg", quality=80)
        ext = page.evaluate("() => ({ text: (document.body ? document.body.innerText : '').trim().slice(0, 11000), interactive: [...new Set(Array.from(document.querySelectorAll('a[href], button, input[placeholder]')).map(e => (e.innerText || e.getAttribute('aria-label') || e.getAttribute('placeholder') || '').trim().slice(0, 70)).filter(Boolean))].slice(0, 24) })")
        print(json.dumps({"ok": True, "url": page.url, "title": (page.title() or target_url)[:200], "zichtbare_tekst": ext.get("text", ""), "klikbare_elementen": ext.get("interactive", [])}))
    finally:
        ctx.close()
"""


class _CleanHtmlExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip, self.in_title, self.title_parts, self.meta_desc, self.chunks = 0, False, [], "", []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg", "iframe", "template"}:
            self._skip += 1
            return
        if self._skip > 0:
            return
        am = {str(k).lower(): str(v or "") for k, v in attrs}
        if t == "title":
            self.in_title = True
        elif t == "meta" and am.get("name", "").lower() in {"description", "og:description"} and am.get("content") and not self.meta_desc:
            self.meta_desc = am["content"].strip()[:400]
        elif t in {"h1", "h2", "h3"}:
            self.chunks.append("\n\n## ")
        elif t == "li":
            self.chunks.append("\n• ")
        elif t in {"p", "div", "section", "article", "tr", "br"}:
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg", "iframe", "template"}:
            self._skip = max(0, self._skip - 1)
        elif tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            c = re.sub(r"[ \t\r\f\v]+", " ", html.unescape(data))
            (self.title_parts if self.in_title else self.chunks).append(c.strip() if self.in_title else c)


class BrowserToolsMixin:
    runtime_root: Path
    mp_dir: Path
    browser_profile_dir: Path
    browser_state_file: Path
    browser_shot_file: Path
    _get_credentials: Any

    @staticmethod
    def _assert_safe_public_https_url(raw_url: str) -> tuple[str, int, str]:
        parsed = urlsplit(raw_url.strip())
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Alleen publieke https:// URL's zonder inloggegevens zijn toegestaan")
        host = parsed.hostname.strip().lower()
        if host == "localhost" or host.endswith((".local", ".internal", ".lan")):
            raise ValueError("Lokale netwerkadressen zijn geblokkeerd voor publieke weblezer")
        port = parsed.port or 443
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        for info in infos:
            addr = ipaddress.ip_address(info[4][0])
            if not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved:
                raise PermissionError(f"Adres {host} verwijst naar een afgeschermd netwerk")
        return host, port, (f"{parsed.path or '/'}?{parsed.query}" if parsed.query else (parsed.path or "/"))

    def handle_deep_web_read_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        final_url, focus_q = str(args.get("url") or "").strip(), str(args.get("focus_vraag") or "").strip()[:240]
        if not final_url:
            return {"ok": False, "message_nl": "Geef een geldige https:// URL op."}
        ctx, raw_bytes, content_type = ssl.create_default_context(), b"", ""
        try:
            for _ in range(4):
                host, port, path = self._assert_safe_public_https_url(final_url)
                conn = http.client.HTTPSConnection(host, port, timeout=8.5, context=ctx)
                try:
                    conn.request("GET", path, headers={"User-Agent": "Mozilla/5.0 (compatible; EvaHouseholdAssistant/2.0)", "Accept": "text/html,application/json,text/plain;q=0.9,*/*;q=0.5", "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8", "Connection": "close"})
                    resp = conn.getresponse()
                    loc, content_type = resp.getheader("Location") or "", (resp.getheader("Content-Type") or "").lower()
                    if resp.status in {301, 302, 303, 307, 308} and loc:
                        final_url = urljoin(final_url, loc)
                        continue
                    raw_bytes = resp.read(524_288)
                    if resp.status >= 400:
                        return {"ok": False, "http_status": resp.status, "url": final_url, "message_nl": f"Website gaf HTTP {resp.status}."}
                    break
                finally:
                    conn.close()
        except Exception as exc:
            return {"ok": False, "url": final_url, "message_nl": f"Kon webpagina niet openen: {exc}"}
        decoded = raw_bytes.decode("utf-8", errors="replace")
        if "application/json" in content_type:
            return {"ok": True, "url": final_url, "focus_vraag": focus_q, "titel": final_url, "inhoud": decoded[:14_000]}
        parser = _CleanHtmlExtractor()
        try:
            parser.feed(decoded)
        except Exception:
            pass
        title_s = " ".join(x for x in parser.title_parts if x).strip()[:200] or final_url
        body_s = re.sub(r"[ \t]+\n", "\n", re.sub(r"\n{3,}", "\n\n", "".join(parser.chunks))).strip()
        if parser.meta_desc and parser.meta_desc not in body_s[:600]:
            body_s = f"Samenvatting: {parser.meta_desc}\n\n{body_s}"
        return {"ok": True, "url": final_url, "focus_vraag": focus_q, "titel": title_s, "inhoud": body_s[:14_000]}

    def get_live_browser_state(self) -> dict[str, Any]:
        raw = read_private_json(self.browser_state_file, {})
        has_shot = self.browser_shot_file.is_file() and not self.browser_shot_file.is_symlink()
        if not raw.get("url") and not has_shot:
            return {"active": False, "url": "", "title": "", "updated_at": "", "has_screenshot": False}
        return {"active": True, "url": str(raw.get("url") or ""), "title": str(raw.get("title") or ""), "last_action": str(raw.get("last_action") or ""), "summary_preview": str(raw.get("summary_preview") or "")[:320], "updated_at": str(raw.get("updated_at") or ""), "has_screenshot": has_shot}

    def _resolve_authorized_ha_browser_origin(self, target_url: str) -> tuple[bool, str, str]:
        tok_file = self.runtime_root / "secrets" / "home-assistant-token"
        token = tok_file.read_text(encoding="utf-8").strip() if tok_file.is_file() else ""
        if not token:
            return False, "", ""
        ha_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
        cands = [self.runtime_root.parent / "eva2-appliance" / "appliance-state.json", self.runtime_root.parent / "workspace" / "appliance-state.json"]
        if self.runtime_root == Path("/var/lib/eva2-local"):
            cands.insert(0, Path("/var/lib/eva2-appliance/appliance-state.json"))
        for st_c in cands:
            if st_c.is_file():
                try:
                    st_d = json.loads(st_c.read_text(encoding="utf-8"))
                    ha_url = str((st_d.get("modules") or {}).get("smart_home", {}).get("url") or (st_d.get("channels") or {}).get("smart_home", {}).get("url") or ha_url).strip()
                    if ha_url:
                        break
                except Exception:
                    pass
        ha_url = (ha_url or "http://homeassistant.local:8123").rstrip("/")
        pt = urlsplit(target_url.strip())
        if pt.scheme not in {"http", "https"} or not pt.hostname:
            return False, "", ""
        allowed: set[tuple[str, str, int]] = set()
        for cu in (ha_url, "http://homeassistant.local:8123"):
            pc = urlsplit(cu)
            if pc.scheme in {"http", "https"} and pc.hostname:
                cp = pc.port or (443 if pc.scheme == "https" else 80)
                allowed.add((pc.scheme, pc.hostname.lower(), cp))
        if (pt.scheme, pt.hostname.lower(), pt.port or (443 if pt.scheme == "https" else 80)) in allowed:
            return True, f"{pt.scheme}://{pt.netloc}", token
        return False, "", ""

    def handle_browser_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie, raw_url = str(args.get("actie") or "open_en_lees").strip().lower(), str(args.get("url") or "").strip()
        doel, invoer = str(args.get("doel_element") or "").strip()[:180], str(args.get("invoer_tekst") or "").strip()[:300]
        if actie == "screenshot_status":
            return {"ok": True, "browser": self.get_live_browser_state()}
        target_url = raw_url or str(self.get_live_browser_state().get("url") or "")
        if not target_url:
            return {"ok": False, "message_nl": "Geef een geldige URL op."}
        ha_ok, ha_origin, ha_tok = self._resolve_authorized_ha_browser_origin(target_url)
        if not ha_ok:
            try:
                self._assert_safe_public_https_url(target_url)
            except Exception as exc:
                return {"ok": False, "url": target_url, "message_nl": f"Browser-veiligheidspoort blokkeerde URL: {exc}"}
        tmp_shot = self.mp_dir / f".browser-shot-{secrets.token_hex(4)}.jpg"
        try:
            proc = subprocess.run([sys.executable, "-c", _PLAYWRIGHT_RUNNER], input=json.dumps({"actie": actie, "url": target_url, "force_goto": bool(raw_url), "doel": doel, "invoer": invoer, "profile_dir": str(self.browser_profile_dir), "shot_path": str(tmp_shot), "ha_origin": ha_origin, "ha_token": ha_tok}), capture_output=True, text=True, timeout=26.0, check=False)  # noqa: S603
            if tmp_shot.is_file():
                atomic_write_private_blob(self.browser_shot_file, tmp_shot.read_bytes())
                tmp_shot.unlink(missing_ok=True)
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("{")]
            if not lines:
                if actie == "open_en_lees":
                    fb = {**self.handle_deep_web_read_tool({"url": target_url, "focus_vraag": doel}), "fallback_reader": True}
                    if fb.get("ok"):
                        write_private_json(self.browser_state_file, {"url": str(fb.get("url") or target_url), "title": str(fb.get("titel") or target_url)[:200], "last_action": actie, "summary_preview": str(fb.get("inhoud") or "")[:320], "updated_at": utc_now_iso()})
                    return fb
                return {"ok": False, "url": target_url, "message_nl": f"Browseractie mislukt: {(proc.stderr or '').strip()[-240:]}"}
            out = json.loads(lines[-1])
            write_private_json(self.browser_state_file, {"url": str(out.get("url") or target_url), "title": str(out.get("title") or target_url), "last_action": actie, "summary_preview": str(out.get("zichtbare_tekst") or out.get("message_nl") or "")[:320], "updated_at": utc_now_iso()})
            return out
        except Exception as exc:
            tmp_shot.unlink(missing_ok=True)
            return {"ok": False, "url": target_url, "message_nl": f"Fout in Eva's browser: {exc}"}

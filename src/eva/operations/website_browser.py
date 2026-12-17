"""An owner signs in on the website itself. Only a fresh, protected page can leave this process."""

from __future__ import annotations

import base64
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import select
import socket
import socketserver
import sys
import threading
import time
from contextlib import contextmanager
from importlib import util
from pathlib import Path
from urllib.parse import quote, urlsplit

_ERROR = "Toegang tot de gevraagde webpagina kon niet worden bevestigd."


class SessionExpired(ValueError):
    """Only before the first approval, when the requested page demands another sign-in."""


def _require(ok):
    if not ok:
        raise ValueError(_ERROR)


def _host(host):
    _require(host and len(host) <= 253 and "." in host)
    for label in host.split("."):
        _require(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label))
    suffix = host.rsplit(".", 1)[1]
    _require(re.fullmatch(r"[a-z]{2,63}|xn--[a-z0-9-]+", suffix))
    _require(suffix not in {"localhost", "local", "internal", "lan", "home", "arpa", "onion", "intranet"})


def _https(url):
    _require(isinstance(url, str) and url.startswith("https://") and not re.search(r"[\x00-\x20\\\x7f]", url))
    p = urlsplit(url)
    _host(p.hostname)
    _require(p.netloc in {p.hostname, f"{p.hostname}:443"})
    return p


def validate_url(url: str) -> None:
    """The owner approves a stable resource, never an authorization URL or a redirect."""
    try:
        p = _https(url)
        _require(len(url) <= 260 and re.fullmatch(r"[/a-zA-Z0-9_.~-]*", p.path))
        _require("?" not in url and "#" not in url and "//" not in p.path)
        _require(not {".", ".."}.intersection(p.path.split("/")))
        _require(not re.search(
            r"(?i)/(sign[-_]?in|log[-_]?in|inloggen|aanmelden|sign[-_]?out|log[-_]?out|"
            r"oauth2?|auth|authorize|callback|access[-_]?token|reset[-_]?password)([/._-]|$)", p.path))
        _require(not re.search(r"[a-zA-Z0-9_~-]{64,}", p.path))
    except (ValueError, TypeError, UnicodeError):
        raise ValueError(_ERROR) from None


def _dial(host):
    # Resolve at the point of connection. Never validate a name and then ask
    # another resolver (e.g. Chromium) to open the corresponding connection.
    _host(host)
    targets = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    _require(targets)
    for _family, _, _, _, address in targets:
        ip = ipaddress.ip_address(address[0])
        _require(ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_link_local))
        if ip.version == 6:
            _require(ip.ipv4_mapped is None and ip.sixtofour is None and ip.teredo is None)
    for family, _, _, _, address in sorted(targets, key=lambda x: x[0] != socket.AF_INET)[:4]:
        client = socket.socket(family, socket.SOCK_STREAM)
        client.settimeout(4)
        try:
            client.connect(address)
            return client
        except OSError:
            client.close()
    raise ValueError(_ERROR)


class _Tunnel(socketserver.StreamRequestHandler):
    """Ephemeral, authenticated CONNECT-only proxy. TLS terminates inside Chromium."""

    def handle(self):
        try:
            self.connection.settimeout(5)
            request = self.rfile.readline(512).decode("ascii")
            match = re.fullmatch(r"CONNECT ([a-z0-9.-]+):443 HTTP/1\.[01]\r\n", request)
            if not match:
                raise ValueError
            permitted = False
            for _ in range(32):
                line = self.rfile.readline(4096)
                if line == b"\r\n":
                    break
                _require(line.endswith(b"\r\n") and b":" in line)
                key, value = line.split(b":", 1)
                if key.lower() == b"proxy-authorization":
                    if not isinstance(self.server, _Server):
                        raise ValueError
                    permitted = hmac.compare_digest(value.strip(), self.server.authorization)
            else:
                raise ValueError
            if not permitted:
                self.connection.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                                        b'Proxy-Authenticate: Basic realm="site"\r\n'
                                        b'Connection: close\r\nContent-Length: 0\r\n\r\n')
                return
            with _dial(match.group(1)) as remote:
                self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                while True:
                    ready, _, _ = select.select([self.connection, remote], [], [], 40)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        (remote if source is self.connection else self.connection).sendall(data)
        except (ValueError, OSError):
            return


class _Server(socketserver.ThreadingTCPServer):
    authorization: bytes
    daemon_threads = True
    request_queue_size = 32

    def handle_error(self, request, client_address):
        pass  # Never log network details.


@contextmanager
def _guard():
    password = secrets.token_urlsafe(24)
    with _Server(("127.0.0.1", 0), _Tunnel) as server:
        server.authorization = b"Basic " + base64.b64encode(("site:" + password).encode())
        thread = threading.Thread(target=server.serve_forever, args=(.1,), daemon=True)
        thread.start()
        try:
            yield {"server": f"http://127.0.0.1:{server.server_address[1]}", "bypass": "<-loopback>",
                   "username": "site", "password": password}
        finally:
            server.shutdown()
            thread.join()


def _route(route, *, read_only=True):
    if read_only and route.request.method not in {"GET", "HEAD", "OPTIONS"}:
        route.abort()
        return
    try:
        _https(route.request.url)
    except ValueError:
        route.abort()
        return
    route.continue_()


def _start_profile(profile):
    # Disable the password manager before the owner can type anything. The
    # browser maintains its own signed-in session. No cookie export/import.
    default = profile / "Default"
    default.mkdir(mode=0o700)
    preferences = {"credentials_enable_service": False, "profile": {"password_manager_enabled": False},
                   "autofill": {"profile_enabled": False, "credit_card_enabled": False}}
    with (default / "Preferences").open("x", encoding="utf-8") as file:
        json.dump(preferences, file)


def _options(proxy) -> dict:
    return {
        "proxy": proxy, "channel": 'chromium', "chromium_sandbox": True, "service_workers": "block", "accept_downloads": False,
        "args": ["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
              "--disable-background-networking", "--disable-features=AutofillServerCommunication",
              "--disable-sync", "--disable-extensions", "--disable-save-password-bubble",
              "--host-resolver-rules=MAP * ~NOTFOUND,EXCLUDE 127.0.0.1"],
    }


# No extraction from the anonymous challenge, the login tab, the OAuth
# provider, or any intermediate redirect. No reading of browser storage.
_LOGIN = """() => {
  const visible = e => e.getClientRects().length > 0;
  if (Array.from(document.querySelectorAll('input[type=password],input[autocomplete=one-time-code],'
      +'input[autocomplete=username],iframe[src*="/login"]')).some(visible)) return true;
  return Array.from(document.forms).some(f => visible(f) &&
    /log[ -]?in|sign[ -]?in|inloggen|aanmelden|password|wachtwoord|authorize/i.test(f.innerText));
}"""

_TEXT = r"""() => {
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let text = '', node;
  while ((node = walk.nextNode()) && text.length < 9000) {
    const e = node.parentElement;
    if (!e || e.closest('script,style,noscript,template,form,input,button,label,textarea,select,'
      +'[contenteditable],[role=textbox],[hidden],[aria-hidden=true],svg,code,pre,iframe')) continue;
    if (!e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) continue;
    const r = document.createRange();
    r.selectNodeContents(node);
    if (!r.getClientRects().length) continue;
    text += node.textContent.slice(0, 9000) + '\n';
  }
  return text;
}"""


def _clean(value):
    rows = []
    for line in value.splitlines():
        if re.search(r"(?i)password|wachtwoord|verificatiecode|passcode|secret|bearer|token|"
                     r"client.id|api.key|sessiecode|cookie|oauth|authorization|access.key|"
                     r"[a-z0-9_=-]{30,}|[a-z][a-z0-9.+-]*://|[?&#][a-z0-9_-]+=", line):
            continue
        row = " ".join("".join(c if c.isprintable() else " " for c in line).split())
        if row:
            rows.append(row)
    text = "\n".join(rows).encode("utf-8")[:6000].decode("utf-8", "ignore").strip()
    _require(text)
    return text


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    _require(remaining > 0)
    return int(remaining * 1000) + 1


def _oauth_redirect(request):
    # Some providers first redirect to a passwordless identity picker. Detect
    # the protocol in the navigation chain, never extract parameter values.
    cursor = request
    for _ in range(12):
        if not cursor or not cursor.redirected_from:
            return False
        query = _https(cursor.url).query
        if all(re.search(rf"(?:^|&){key}=", query) for key in ("client_id", "response_type", "redirect_uri")):
            return True
        cursor = cursor.redirected_from
    return False


def _read(context, url, deadline, *, anonymous, form=False, dynamic=False, allow_expired=False, on_page=None):
    page = context.new_page()
    if on_page:
        on_page(page)
    if form:
        # Attach before the first navigation. Untrusted scripts, onload
        # handlers and autosave scripts cannot act in a form-edit tab.
        session = context.new_cdp_session(page)
        session.send("Emulation.setScriptExecutionDisabled", {"value": True})
    page.set_default_timeout(min(16000, _remaining(deadline)))
    response = page.goto(url, wait_until="domcontentloaded")
    _require(response is not None)
    if (form or dynamic) and allow_expired and not anonymous and response.status in (401, 403) and response.url == url:
        raise SessionExpired(_ERROR)
    if anonymous and response.status in (401, 403):
        _require(response.url == url)
        return
    _require(response.status == 200 and "text/html" in response.headers.get("content-type", "").lower())
    page.wait_for_timeout(1100)
    _remaining(deadline)
    _require(not page.evaluate("""() => !!document.querySelector(
        'iframe[src*="captcha"], input[name=cf-turnstile-response], #challenge-running') ||
        /verify you are human|bevestig dat u een mens bent/i.test(document.body.innerText.slice(0,1200))"""))
    current = _https(page.url)
    login = page.evaluate(_LOGIN)
    if (form or dynamic) and allow_expired and not anonymous and login:
        raise SessionExpired(_ERROR)
    if anonymous:
        # A redirect alone, a site-wide sign-in link or a public HTTP 200
        # are not enough to conclude that the requested page is private.
        _require(login or _oauth_redirect(response.request) or (page.url != url and re.search(
            r"(?i)/(sign[-_]?in|log[-_]?in|inloggen|aanmelden|oauth2?/authorize|authorize)([/?.#]|$)",
            current.path + "/",
        )))
        return
    _require(not login and not any(
        _https(f.url) and f.evaluate(_LOGIN) for f in page.frames if f != page.main_frame and f.url.startswith("https://")
    ))
    _require(page.url == url and response.url == url and not response.request.redirected_from)
    _require(not re.search(r"(?i)(verify you are human|captcha|attention required)", page.title()))
    if form or dynamic:
        return page
    text = _clean(page.evaluate(_TEXT))
    _require(page.url == url and not page.evaluate(_LOGIN))
    page.close()
    return text


def _confirm(page, url, deadline, *, done):
    title = "Geef terug aan Eva" if done else "Sta aanmelden toe"
    info = ("Klik alleen als je met het juiste account bent ingelogd. Eva controleert daarna de pagina "
            "en kan deze later opnieuw lezen. De andere tabbladen in dit venster gaan dicht." if done else
            "Controleer het adres voordat je inlogt. De website opent in een apart tabblad. "
            "Log daar zelf in en ga daarna terug naar dit tabblad. Sluit het venster om te stoppen.")
    doc = f"""<!doctype html><meta charset="utf-8"><title>Eva · koppelen</title>
    <style>body{{font:20px/1.5 system-ui;margin:9vh auto;max-width:38em;padding:1em;color:#103c3b}}
    p{{overflow-wrap:anywhere}}button{{background:#075956;color:white;border:0;border-radius:8px;
    font:inherit;padding:.6em 1em;cursor:pointer}}</style>
    <h1>{html.escape(urlsplit(url).hostname or '')}</h1>
    <p>{html.escape(url)}</p><p>{info}</p>
    <button onclick="if(event.isTrusted)document.body.dataset.ready='yes'">{title}</button>"""
    address = "data:text/html;charset=utf-8," + quote(doc, safe="")
    page.goto(address, timeout=_remaining(deadline))
    return address


def _await_click(page, address, deadline):
    page.wait_for_function("() => document.body.dataset.ready === 'yes'", timeout=_remaining(deadline))
    _require(page.url == address)


def _owner(context, url, deadline):
    control = context.pages[0]
    address = _confirm(control, url, deadline, done=False)
    control.bring_to_front()
    _await_click(control, address, deadline)
    address = _confirm(control, url, deadline, done=True)
    site = context.new_page()
    site.bring_to_front()
    site.goto(url, wait_until="commit", timeout=min(18000, _remaining(deadline)))
    _await_click(control, address, deadline)


def _clear(context):
    # Keep one empty tab. Never restore an OAuth provider's page on the next launch.
    blank = context.new_page()
    for tab in context.pages:
        if tab != blank:
            tab.close(run_before_unload=False)
    _require(context.pages == [blank])


def _sibling(name):
    if __package__:
        from eva.operations import website_action, website_dynamic, website_forms, website_wizard

        return {"website_action": website_action, "website_forms": website_forms, "website_dynamic": website_dynamic,
                "website_wizard": website_wizard}[name]
    # The worker is invoked as an isolated script. Do not put its working
    # directory, a Chromium profile, or the rest of the application on sys.path.
    if name not in {"website_forms", "website_action", "website_dynamic", "website_wizard"}:
        raise ValueError(_ERROR)
    source = Path(__file__).with_name(name + ".py")
    spec = util.spec_from_file_location(name, source)
    if spec is None or spec.loader is None:
        raise ValueError(_ERROR)
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _PreviewRequired(Exception):
    """No effect has been authorized. The owner needs to see this page's new shape."""


def _session(engine, profile, url, interactive, deadline, *, action=None, authorize=None, known=()):
    if action is not None:
        _sibling("website_action").validate_action(url, action)
    with _guard() as proxy:
        options = _options(proxy)
        with engine.chromium.launch_persistent_context("", headless=True,
                timeout=min(16000, _remaining(deadline)), **options) as probe:
            probe.route("**/*", _route)
            _read(probe, url, deadline, anonymous=True)
        options = _options(proxy)
        if interactive:
            _start_profile(profile)
        else:
            options["args"].append("--restore-last-session")
        with engine.chromium.launch_persistent_context(str(profile), headless=not interactive and (action is None or bool(known)),
                timeout=min(16000, _remaining(deadline)), **options) as context:
            _clear(context)
            if interactive:
                def allow_login(route):
                    _route(route, read_only=False)

                context.route("**/*", allow_login)
                _owner(context, url, deadline)
                _clear(context)
                context.unroute("**/*", allow_login)
            context.route("**/*", _route)
            if action is None:
                text = _read(context, url, deadline, anonymous=False)
            else:
                forms = _sibling("website_forms")
                context.route_web_socket("**/*", lambda ws: ws.close())
                context.on("page", lambda p: p.close() if p.opener() is not None else None)

                def restricted(route):
                    req = route.request
                    if req.method not in {"GET", "HEAD"} or urlsplit(req.url).netloc != urlsplit(url).netloc:
                        route.abort()
                    else:
                        _route(route)

                context.route("**/*", restricted)
                text = forms.apply(context, url, action, deadline, rules=_sibling("website_action"),
                                   validate_url=validate_url, click=_await_click, remaining=_remaining,
                                   open_page=_read, authorize=authorize, known=known, preview=_PreviewRequired,
                                   dynamic=_sibling("website_dynamic"), forms=forms,
                                   wizard=_sibling("website_wizard") if "steps" in action else None)
            _clear(context)
            _remaining(deadline)
            return text


def run_browser(profile: Path, url: str, *, interactive: bool, timeout: int,
                action: dict | None = None, authorize=None, known=()) -> str:
    """Open one isolated site profile. The caller owns the lock and hard process deadline."""
    try:
        validate_url(url)
        target = urlsplit(url)
        url = f"https://{target.hostname}{target.path or '/'}"
        _require(type(interactive) is bool and type(timeout) is int and 1 <= timeout <= 1800)
        _require(profile.is_absolute() and profile.resolve() == profile and profile != Path("/"))
        if interactive:
            profile.mkdir(mode=0o700, exist_ok=True)
            _require(not any(profile.iterdir()))
        else:
            _require((profile / "Default").is_dir() and not (profile / "Default").is_symlink())
        _require(profile.stat().st_uid == os.getuid() and profile.stat().st_mode & 0o077 == 0)
        if (interactive or action is not None) and not os.getenv("DISPLAY") and Path("/mnt/wslg/.X11-unix/X0").is_socket():
            os.environ["DISPLAY"] = ":0"
        from importlib import import_module

        deadline = time.monotonic() + timeout
        with import_module("playwright.sync_api").sync_playwright() as engine:
            _require(not known or (action is not None and not interactive))
            try:
                text = _session(engine, profile, url, interactive, deadline, action=action, authorize=authorize, known=known)
            except _PreviewRequired:
                _require(known and not interactive)
                text = _session(engine, profile, url, False, deadline, action=action, authorize=authorize)
            if isinstance(text, str) and text:
                return text
            raise ValueError
    except SessionExpired:
        raise
    except Exception:  # noqa: BLE001 - Chromium errors may contain private page contents
        raise ValueError(_ERROR) from None


def _permit(fd, mode="once", digest: str | list[int] = ""):
    # The private parent channel survives for all independently verified stages.
    with socket.socket(fileno=os.dup(fd)) as peer:
        peer.settimeout(8)
        if mode == "verified":
            if not isinstance(digest, list) or not 1 <= len(digest) <= 8:
                raise ValueError(_ERROR)
            _require(all(type(i) is int and 0 <= i < 8 for i in digest) and len(set(digest)) == len(digest))
            peer.sendall(b"V" + bytes([sum(1 << i for i in digest)]))
        else:
            if not isinstance(digest, str):
                raise ValueError(_ERROR)
            tag = {"once": b"?", "remember": b"S", "reuse": b"R"}[mode]
            peer.sendall(tag + digest.encode("ascii"))
        return peer.recv(1) == b"+"


def _main():
    os.umask(0o077)
    try:
        raw = sys.stdin.buffer.read(16385)
        _require(len(raw) <= 16384)
        req = json.loads(raw)
        action = req.get("action")
        if action is not None:
            _require(type(req["approval_fd"]) is int and req["approval_fd"] > 2)
            os.set_inheritable(req["approval_fd"], False)
        text = run_browser(Path(req["profile"]), req["url"], interactive=req["interactive"], timeout=req["timeout"],
                           action=action, known=req.get("known", ()),
                           authorize=lambda *args: _permit(req["approval_fd"], *args))
        print(json.dumps({"ok": True, "text": text}))
    except SessionExpired:
        print('{"ok":false,"expired":true}')
    except Exception:  # noqa: BLE001 - the isolated worker emits only a boolean on failure
        print('{"ok":false}')


if __name__ == "__main__":
    _main()

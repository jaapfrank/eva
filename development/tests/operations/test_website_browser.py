"""Login evidence and process boundaries. Optional Chromium uses only local synthetic websites."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from eva.operations.mcp_plugins import website_browser as site


@pytest.mark.parametrize("url", [
    "http://web.example.com/orders", "https://127.0.0.1", "https://[::1]", "https://169.254.169.254/",
    "https://web.local/", "https://test.localhost/", "https://localhost/", "https://user@web.example.com/",
    "https://web.example.com/a/../b", "https://web.example.com/%2e%2e/order",
    "https://web.example.com/?auth=unused", "https://web.example.com/#once",
    "https://web.example.com\\@site.example.com", "https://web.example.com:8443/path",
    "https://web.example.com/oauth/authorize", "https://web.example.com/callback",
    "https://web.example.com/login", "https://web.example.com/log-out", "https://web.example.com/\n", "https://0x7f.1", "https://web.example.com/" + "a" * 261,
])
def test_unstable_or_local_destinations_are_rejected(url):
    with pytest.raises(ValueError) as err:
        site.validate_url(url)
    assert url not in str(err.value)


def test_validation_never_resolves_and_accepts_stable_pages(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_kw: pytest.fail("unexpected DNS"))
    site.validate_url("https://orders.example.com/account/view-32")
    site.validate_url("https://orders.example.com:443/")


@pytest.mark.parametrize("ip", ["127.0.0.1", "192.168.10.5", "169.254.0.1", "::1", "fe80::1",
                                "2002:0808:0808::1", "::ffff:8.8.8.8", "100.64.0.1", "ff02::1"])
def test_any_private_dns_result_blocks_entire_tunnel(monkeypatch, ip):
    targets = [(socket.AF_INET, 1, 6, "", (addr, 443)) for addr in ("8.8.8.8", ip)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_kw: targets)
    monkeypatch.setattr(socket, "socket", lambda *_a, **_kw: pytest.fail("unexpected connection"))
    with pytest.raises(ValueError):
        site._dial("orders.example.com")


def test_only_owner_login_allows_post_and_never_cleartext_or_local_urls():
    seen = []
    request = SimpleNamespace(method="POST", url="https://account.example.com/form")
    route = SimpleNamespace(request=request, continue_=lambda: seen.append(True), abort=lambda: seen.append(False))
    site._route(route)
    site._route(route, read_only=False)
    request.url = "https://127.0.0.1/admin"
    site._route(route, read_only=False)
    request.url = "http://account.example.com/login"
    site._route(route, read_only=False)
    assert seen == [False, True, False, False]


def test_passwordless_authorization_flow_requires_an_actual_redirect():
    req = SimpleNamespace(url="https://accounts.example.com/choose?client_id=client&response_type=code&redirect_uri=home",
                          redirected_from=None)
    assert not site._oauth_redirect(req)
    req.redirected_from = SimpleNamespace(redirected_from=None)
    assert site._oauth_redirect(req)
    req.url = "https://accounts.example.com/main?promoted=1"
    assert not site._oauth_redirect(req)


def test_clean_visible_text_skips_credentials_and_limits_bytes():
    clean = site._clean("Order 17\nOAuth token: secret\nhttps://auth.example.com/return?code=secret\n"
                        + "é " * 3300)
    assert clean.startswith("Order 17\n") and "secret" not in clean
    assert len(clean.encode()) <= 6000


def test_bad_request_is_generic_even_in_isolated_process(tmp_path):
    result = subprocess.run([sys.executable, "-I", str(site.__file__)], input=json.dumps({
        "interactive": True, "timeout": 12, "profile": str(tmp_path),
        "url": "https://user:example@site.example.com/path?private=true",
    }), check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == {"ok": False}
    assert not result.stderr and not list(tmp_path.iterdir())


def test_no_profile_reuse_during_login(tmp_path):
    (tmp_path / "existing").mkdir()
    with pytest.raises(ValueError):
        site.run_browser(tmp_path, "https://shop.example.com/portal", interactive=True, timeout=1)


def _certificate(tmp_path):
    key, cert = tmp_path / "site.key", tmp_path / "site.pem"

    def openssl(*args, data=None):
        return subprocess.run(["openssl", *args], input=data, capture_output=True, check=True).stdout

    openssl("req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-nodes", "-subj", "/CN=account.example.com", "-addext",
            "subjectAltName=DNS:account.example.com,DNS:auth.example.com")
    pub = openssl("x509", "-in", str(cert), "-pubkey", "-noout")
    der = openssl("pkey", "-pubin", "-outform", "DER", data=pub)
    return cert, key, base64.b64encode(hashlib.sha256(der).digest()).decode()


def _site(flow, revoked):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path
            if path == "/portal":
                if not revoked.is_set() and self.headers.get("Cookie") == "user=localdemo":
                    self.body("<h1>Order 17</h1><form>private form<input value='private input'></form>"
                              "<script>document.write('<div hidden>private info</div>')</script>"
                              "<em>Return?code=private</em><p>27 available</p>")
                elif flow == "form":
                    self.body('<form action="/admit"><input type=password><button>Enter</button></form>')
                else:
                    self.redirect("https://auth.example.com/oauth/authorize?state=local")
            elif path.startswith("/oauth/authorize"):
                self.body('<a href="https://account.example.com/admit?code=private">Confirm</a>')
            elif path.startswith("/admit"):
                self.redirect("/portal", session=True)
            elif path == "/public":
                self.body("Normal public page")
            else:
                self.send_error(404)

        def body(self, text):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(text.encode())

        def redirect(self, url, session=False):
            self.send_response(302)
            if session:
                self.send_header("Set-Cookie", "user=localdemo; Path=/; Secure; HttpOnly; SameSite=Lax")
            self.send_header("Location", url)
            self.end_headers()

    return Handler


@pytest.mark.skipif(os.environ.get("EVA_TEST_MANAGED_SITE_BROWSER") != "1", reason="optional Chromium")
@pytest.mark.parametrize("flow", ["form", "oauth"])
def test_real_chromium_owner_to_verified_read(monkeypatch, tmp_path, flow):
    api = pytest.importorskip("playwright.sync_api")
    cert, key, fingerprint = _certificate(tmp_path)

    def options(proxy):
        result = original_options(proxy)
        result["args"].append("--ignore-certificate-errors-spki-list=" + fingerprint)
        return result

    original_click = site._await_click
    original_options = site._options

    def interact(page, address, deadline):
        if page.locator("button").inner_text() == "Geef terug aan Eva":
            other = page.context.pages[-1]
            other.get_by_text("Enter" if flow == "form" else "Confirm").click(timeout=8000)
            other.get_by_text("Order 17").wait_for(timeout=8000)
        page.locator("button").click(timeout=5000)
        original_click(page, address, deadline)

    monkeypatch.setattr(site, "_options", options)
    monkeypatch.setattr(site, "_await_click", interact)
    profile = tmp_path / "isolated"
    profile.mkdir(mode=0o700)
    url = "https://account.example.com/portal"
    revoked = threading.Event()
    with ThreadingHTTPServer(("127.0.0.1", 0), _site(flow, revoked)) as server, api.sync_playwright() as pw:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def dial(host):
            if host not in {"auth.example.com", "account.example.com"}:
                raise ValueError
            return socket.create_connection(("127.0.0.1", server.server_port))

        monkeypatch.setattr(site, "_dial", dial)

        def hidden(*args, **kwargs):
            kwargs["headless"] = True
            return pw.chromium.launch_persistent_context(*args, **kwargs)

        engine = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=hidden))
        try:
            def read(interactive, target=url):
                return site._session(engine, profile, target, interactive, site.time.monotonic() + 40)

            assert read(True) == "Order 17\n27 available"
            assert read(False) == "Order 17\n27 available"
            with pytest.raises(ValueError):
                read(False, "https://account.example.com/public")
            revoked.set()
            with pytest.raises(ValueError):
                read(False)
        finally:
            server.shutdown()
            worker.join()

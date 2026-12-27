"""Ephemeral Android emulator HTTP peer; no real household data or network access."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import ssl
import sys

root = Path(sys.argv[1])


class Fixture(BaseHTTPRequestHandler):
    def resource(self, content_type, body):
        self.send_response(200)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def do_GET(self):
        paired = "eva_fixture=paired" in self.headers.get("Cookie", "")
        if paired and self.path == "/wand?fixture=unavailable":
            self.send_error(503)
            return
        if paired and self.path == "/wand?fixture=missing-script":
            self.resource("text/html", '<script src="/internal/v1/appliance/static/eva-voice.js?fail"></script>')
            return
        # No network endpoint serves wall-assets. A matching APK must supply
        # them, while the stale digest must follow the server fallback.
        if paired and self.path in ("/wand?fixture=bundle", "/wand?fixture=stale"):
            digest = re.search(r" EvaWall/([0-9a-f]{64})(?: |$)", self.headers.get("User-Agent", ""))
            if not digest:
                self.send_error(400)
                return
            revision = digest[1] if self.path.endswith("bundle") else "0" * 64
            self.resource("text/html", '<!doctype html><html lang="nl"><head>'
                          f'<script data-school src="/internal/v1/appliance/wall-assets/{revision}/wall.js" '
                          'onerror="location.replace(&quot;/wand?kiosk=1&amp;web=1&quot;)"></script>')
            return
        if paired and self.path == "/wand?fixture=bundle&web=1":
            self.resource("text/html", "<title>Script fallback</title>")
            return
        if paired and self.path == "/wand?kiosk=1&web=1":
            self.resource("text/html", "<title>Web fallback</title>")
            return
        if paired and self.path == "/internal/v1/appliance/static/eva-voice.js":
            self.resource("application/javascript", "window.onlineVoice=true;")
            return
        if paired and self.path == "/internal/v1/appliance/wall-dashboard/school.js":
            self.resource("application/javascript",
                          "if(window.onlineVoice && document.getElementById('eva-voice-status')"
                          " && document.compatMode==='CSS1Compat') document.title='Local wall';")
            return
        if self.path == "/seen":
            if paired:
                (root / "paired").touch()
            self.send_response(204)
            self.end_headers()
            return
        if self.path != "/?kiosk=1":
            self.send_error(404)
            return
        self.send_response(200)
        if not paired and not (root / "existing-session-only").exists():
            self.send_header("Set-Cookie", "eva_fixture=paired; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=3600")
        self.send_header("Content-Type", "text/html")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if paired:
            self.wfile.write(b"<title>Eva fixture paired</title>")
        else:
            self.wfile.write(b"<title>Pairing needed</title>")
        self.wfile.write(b"<script>fetch('/seen',{credentials:'same-origin'})</script>")

    def log_message(self, _format, *_args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 8766), Fixture)
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.load_cert_chain(root / "cert.pem", root / "key.pem")
server.socket = tls.wrap_socket(server.socket, server_side=True)
server.serve_forever()

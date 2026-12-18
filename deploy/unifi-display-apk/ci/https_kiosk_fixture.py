"""Ephemeral Android emulator HTTP peer; no real household data or network access."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import ssl
import sys

root = Path(sys.argv[1])


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        paired = "eva_fixture=paired" in self.headers.get("Cookie", "")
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

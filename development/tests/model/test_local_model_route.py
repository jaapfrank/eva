"""Only isolated local endpoints and synthetic provider requests."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import shutil
import ssl
import subprocess
from threading import Thread
import pytest

from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.bootstrap.optional_model_providers import OptionalModelProviders


@contextmanager
def local_receiver(tls=None):
    calls = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name = body["tools"][0]["function"]["name"]
            call = {"id": "test", "type": "function",
                    "function": {"name": name, "arguments": '{"echoed":"eva-provider-check"}'}}
            response = {"id": "test", "object": "chat.completion", "created": 1, "model": body["model"],
                        "choices": [{"index": 0, "finish_reason": "tool_calls",
                                     "message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
                        "usage": {"prompt_tokens": 31, "completion_tokens": 12, "total_tokens": 43}}
            data = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        if tls:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        scheme = "https" if tls else "http"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"{scheme}://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("private_https", [False, True])
def test_local_provider_check_goes_directly_to_the_configured_model(tmp_path, monkeypatch, private_https):
    tls = None
    if private_https:
        openssl = shutil.which("openssl")
        if not openssl:
            pytest.skip("OpenSSL required for the temporary loopback certificate")
        cert, key = tmp_path / "test.pem", tmp_path / "test.key"
        subprocess.run([openssl, "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    with local_receiver(tls) as (endpoint, direct), local_receiver() as (proxy, forwarded):
        for key in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(key, proxy)
        for key in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        baseline = PydanticConversationModel(auth_file=tmp_path / "no-subscription-key")
        control = OptionalModelProviders(baseline, tmp_path / "connections")
        identifier = control.settings.configure(kind="openai_compatible", label="Local",
                                                endpoint=endpoint + "/v1", model="test-model", api_key="")
        assert control.check(identifier)["connections"][0]["check_state"] == "ready"
        assert not forwarded
        assert direct == ["/v1/chat/completions"]


def test_local_aliases_and_fresh_followup_clients_keep_the_same_boundary(tmp_path, monkeypatch):
    import asyncio
    import httpx2
    from eva.adapters.model.optional_backends import OptionalBackend
    from eva.operations.model_provider_settings import ModelProviderSettings

    seen = []

    class ObservedClient(httpx2.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            if not self.trust_env:
                context = kwargs["verify"]
                assert isinstance(context, ssl.SSLContext)
                assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
            seen.append((self.trust_env, self.follow_redirects))

    monkeypatch.setattr(httpx2, "AsyncClient", ObservedClient)
    settings = ModelProviderSettings(tmp_path / "connections")
    for host in ("[::1]", "localhost", "host.docker.internal", "models.example.test"):
        identifier = settings.configure(kind="openai_compatible", label="Test", model="test-model",
                                        endpoint=f"https://{host}/v1", api_key="synthetic-key-not-real")
        backend = OptionalBackend(settings, identifier, transport=httpx2.MockTransport(lambda r: pytest.fail()))
        for _ in range(2):
            backend._next_backend()
            asyncio.run(backend.client.close())
    assert seen == [(False, False)] * 6 + [(True, False)] * 2

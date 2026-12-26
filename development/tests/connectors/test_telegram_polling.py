"""Local HTTP/1.1 provider. No credentials, external requests or real messages."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import time

import pytest

from eva.adapters.connectors import telegram
from eva.application.telegram_ingress import TelegramProviderRateLimited


@contextmanager
def endpoint(*actions):
    seen = []
    remaining = list(actions)

    class Server(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.client_address, self.path.rsplit("/", 1)[-1], json.loads(data)))
            action = remaining.pop(0)
            if callable(action):
                action()
            if action == "redirect":
                self.send_response(307)
                self.send_header("Location", "/redirect-target")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if action == "reset":
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            body = b'{"ok":true,"result":[]}'
            if action == "limit":
                body = b'{"ok":false,"error_code":429,"parameters":{"retry_after":7}}'
            if action == "oversize":
                body += b" " * 120
            self.send_response(429 if action == "limit" else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if action == "split":
                self.wfile.write(body[:8])
                self.wfile.flush()
                time.sleep(0.06)
                body = body[8:]
            try:
                self.wfile.write(body)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()
            thread.join(3)


def adapter(url, **kwargs):
    return telegram.TelegramBotApiAdapter(bot_token="123456:fixture", timeout_seconds=5,
                                          api_base_url=url, **kwargs)


def test_partial_tcp_read_cannot_truncate_a_valid_update():
    with endpoint("split") as (url, seen):
        assert adapter(url).poll(offset=8) == ()
        assert len(seen) == 1


def test_polls_share_one_connection_across_worker_threads_and_reconnect_once():
    with endpoint("ok", "split", "reset", "ok", "limit", "ok") as (url, seen):
        polling = telegram.TelegramPollingSession()
        api = adapter(url, polling=polling)
        try:
            for offset in (10, 11, 12):
                with ThreadPoolExecutor(1) as worker:
                    assert worker.submit(api.poll, offset=offset).result(5) == ()
            with pytest.raises(TelegramProviderRateLimited) as error:
                api.poll(offset=13)
            assert error.value.retry_after_seconds == 7
            assert api.poll_control(offset=13) == ()
        finally:
            polling.close()
        polling.close()
        assert [p["offset"] for _, _, p in seen] == [10, 11, 12, 12, 13, 13]
        assert [p["timeout"] for _, _, p in seen] == [5, 5, 5, 5, 5, 1]
        assert len({address for address, _, _ in seen}) == 2
        assert all(method == "getUpdates" for _, method, _ in seen)
        with pytest.raises(RuntimeError):
            api.poll(offset=14)


def test_bounded_failure_and_no_mutation_retry():
    with endpoint("reset", "reset", "reset", "oversize") as (url, seen):
        polling = telegram.TelegramPollingSession()
        api = adapter(url, polling=polling)
        try:
            with pytest.raises(RuntimeError, match="getUpdates failed"):
                api.poll(offset=81)
            with pytest.raises(RuntimeError, match="sendMessage failed"):
                api._call("sendMessage", {"text": "test"})
            with pytest.raises(RuntimeError, match="too large"):
                api._call("getUpdates", {"offset": 81}, maximum_response_bytes=32)
        finally:
            polling.close()
        assert [method for _, method, _ in seen] == ["getUpdates", "getUpdates", "sendMessage", "getUpdates"]


def test_shutdown_from_an_event_loop_and_distinct_bot_ownership():
    async def exercise(url):
        polling = telegram.TelegramPollingSession()
        try:
            assert await asyncio.to_thread(adapter(url, polling=polling).poll, offset=2) == ()
            with pytest.raises(RuntimeError):
                await asyncio.to_thread(adapter(url, polling=polling).poll, offset=3)
        finally:
            await asyncio.to_thread(polling.close)

    with endpoint("ok") as (url, seen):
        asyncio.run(exercise(url))
        assert len(seen) == 1

@pytest.mark.parametrize("method", ["sendMessage", "getUpdates"])
def test_redirect_does_not_repeat_the_request(method):
    with endpoint("redirect", "ok") as (url, seen):
        with pytest.raises(RuntimeError, match="redirect"):
            adapter(url)._call(method, {"offset": 1})
        assert [name for _, name, _ in seen] == [method]


def test_close_cancels_pending_poll_without_retry_or_delivery():
    started = threading.Event()
    release = threading.Event()

    def hold():
        started.set()
        release.wait(5)

    with endpoint(hold, "ok") as (url, seen), ThreadPoolExecutor(2) as worker:
        polling = telegram.TelegramPollingSession()
        api = adapter(url, polling=polling)
        request = worker.submit(api.poll, offset=92)
        try:
            assert started.wait(2)
            worker.submit(polling.close).result(timeout=2)
            with pytest.raises(RuntimeError, match="closed"):
                request.result(timeout=1)
        finally:
            release.set()
            polling.close()
        assert len(seen) == 1

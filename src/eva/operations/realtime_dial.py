"""One startup budget for ChatGPT WebRTC. No audio, user data or API calls in probes."""
from __future__ import annotations

from queue import Empty
import socket
import threading
import time

# The wall ends setup at 10.5s, including local ICE, HTTP and the data channel.
DIAL_SECONDS = 7.8
DNS_SECONDS = 3.2
_DNS_SLOT = threading.BoundedSemaphore(2)


def remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("ChatGPT Live reageert te traag. De verbinding is gestopt.")
    return seconds


class Dial:
    def __init__(self):
        self.started = time.monotonic()
        self.deadline = self.started + DIAL_SECONDS
        self.phase = "worker"
        self._resolved = threading.Event()
        self._lookup = False
        self._attempts = 0

    def start_lookup(self):
        # getaddrinfo may block beyond the screen's deadline. Limit outstanding
        # probes and never send a WebRTC request from a detached thread.
        self._lookup = True
        if not _DNS_SLOT.acquire(blocking=False):
            return
        try:
            threading.Thread(target=self._resolve, name="eva-dial-dns", daemon=True).start()
        except RuntimeError:
            _DNS_SLOT.release()

    def _resolve(self):
        try:
            for pause in (0, .2, .4, .8, 1.2):
                if time.monotonic() + pause >= self.started + DNS_SECONDS:
                    break
                if pause:
                    time.sleep(pause)
                self._attempts += 1
                try:
                    if socket.getaddrinfo("chatgpt.com", 443, type=socket.SOCK_STREAM):
                        self._resolved.set()
                        break
                except OSError:
                    pass
        finally:
            _DNS_SLOT.release()

    def ready(self):
        self.phase = "dns"
        if self._lookup and not self._resolved.wait(max(0., self.started + DNS_SECONDS - time.monotonic())):
            raise TimeoutError("Eva kan het internetadres van ChatGPT niet bereiken. Controleer de internetverbinding van de Eva-computer.")
        if self._attempts > 1:
            self.log("recovered")
        self.phase = "start"

    def log(self, result="failed"):
        elapsed = int((time.monotonic() - self.started) * 1000)
        print(f"Eva realtime dial={result} phase={self.phase} elapsed_ms={elapsed} dns_attempts={self._attempts}", flush=True)

    def answer(self, worker, params):
        self.phase = "start"
        remaining(self.deadline)
        worker.seq += 1
        send(worker, self.deadline, {"id": worker.seq, "method": "thread/realtime/start", "params": params})
        try:
            worker.wait_for_rpc_id(worker.seq, timeout_s=remaining(self.deadline))
        except RuntimeError:
            return ""
        self.phase = "answer"
        while True:
            try:
                ev = worker.inbox.get(timeout=min(1., remaining(self.deadline)))
            except Empty:
                if worker.proc.poll() is not None:
                    return ""
                continue
            if ev is None:
                return ""
            method = ev.get("method")
            data = ev.get("params") or {}
            if data.get("threadId") != worker.thread_id:
                continue
            if method in {"thread/realtime/error", "thread/realtime/closed"}:
                return ""
            if method == "thread/realtime/sdp" and isinstance(data.get("sdp"), str):
                remaining(self.deadline)
                return data["sdp"]


def retire(resource):
    # The session was already revoked under the hub lock. Waiting for process
    # exit must not consume the next caller's setup time.
    try:
        threading.Thread(target=resource.close, name="eva-dial-retire", daemon=True).start()
    except RuntimeError:
        resource.close()


def send(worker, deadline, message):
    # A full stdin pipe can otherwise block even before RPC polling begins.
    lock = threading.Lock()
    finished = False

    def interrupt():
        with lock:
            if not finished:
                worker.close()

    timer = threading.Timer(remaining(deadline), interrupt)
    timer.daemon = True
    timer.start()
    try:
        worker.send_obj(message)
    except OSError as exc:
        raise RuntimeError("De verbindingsdienst is gestopt.") from exc
    finally:
        with lock:
            finished = True
            timer.cancel()
    remaining(deadline)

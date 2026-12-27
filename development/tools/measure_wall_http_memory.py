"""Measure retained memory after wall updates through a loopback-only HA fixture."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter
from typing import Any

from eva.adapters.connectors.home_assistant_rooms import ha_http_request
from eva.operations.wall_dashboard import WallDashboardStore, build_wall_dashboard_snapshot
from development.tools.measure_wall_memory import resident_mib


class _States(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    inventory = json.dumps([
        {"entity_id": f"light.test_{index}", "state": "on",
         "attributes": {"friendly_name": f"Lamp 💡 {index}", "description": "x" * 640}}
        for index in range(2200)
    ], ensure_ascii=False).encode()

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/api/states":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.inventory)))
        self.end_headers()
        self.wfile.write(self.inventory)


def measure(directory: Path, origin: str) -> None:
    store = WallDashboardStore(directory / "wall.json")
    config = store.load()

    def request(method: str, path: str, timeout: float) -> tuple[int, bytes]:
        status, _, data = ha_http_request(origin, "fixture", method, path, timeout=timeout)
        return status, data

    def snapshot(index: int) -> str:
        result = build_wall_dashboard_snapshot(
            store=store, family_board={}, loaded_config=config, ha_requester=request,
            now_local=datetime(2026, 12, 26, 12),
        )
        home = result["home_assistant"]
        if not home["connected"] or len(home["controls"]) != 8:
            raise RuntimeError(f"Incomplete snapshot {index}")
        return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()

    with ThreadPoolExecutor(max_workers=4) as pool:
        expected = pool.submit(snapshot, 0).result()
        before = resident_mib()
        start = perf_counter()
        replies = set(pool.map(snapshot, range(1, 161)))
        elapsed = perf_counter() - start
        after = resident_mib()
        if replies != {expected}:
            raise RuntimeError("Wall replies differ")
        print(f"{expected[:16]} 160 identical replies in {elapsed:.2f}s, "
              f"RSS with idle pool {before:.1f} -> {after:.1f} MiB")


if __name__ == "__main__":
    with TemporaryDirectory() as root, ThreadingHTTPServer(("127.0.0.1", 0), _States) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            measure(Path(root), f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            thread.join()

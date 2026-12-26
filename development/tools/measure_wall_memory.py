"""Exercise the real wall renderer without a connected house. Run with PYTHONPATH=src."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter

from eva.operations.wall_dashboard import WallDashboardStore, build_wall_dashboard_snapshot


def resident_mib() -> float:
    return int(Path("/proc/self/status").read_text().split("VmRSS:")[1].split()[0]) / 1024


def measure(directory: Path) -> None:
    store = WallDashboardStore(directory / "wall.json")
    config = store.load()
    states = json.dumps([
        {"entity_id": f"light.test_{index}", "state": "on",
         "attributes": {"friendly_name": f"Lamp {index}", "description": "x" * 640}}
        for index in range(2400)
    ]).encode()
    assert len(states) < 2 * 1024 * 1024
    barrier = Barrier(16, timeout=30)

    def request(method: str, path: str, timeout: float) -> tuple[int, bytes]:
        assert (method, path) == ("GET", "/api/states")
        return 200, states

    def snapshot(index: int) -> bytes:
        barrier.wait()
        result = build_wall_dashboard_snapshot(
            store=store, family_board={}, loaded_config=config, ha_requester=request,
            now_local=datetime(2026, 12, 26, 12),
        )
        assert result["home_assistant"]["connected"]
        assert len(result["home_assistant"]["controls"]) == 8
        return json.dumps(result, sort_keys=True).encode()

    with ThreadPoolExecutor(max_workers=barrier.parties) as pool:
        start = perf_counter()
        before = resident_mib()
        count = barrier.parties * 10
        replies = set(pool.map(snapshot, range(count)))
        if len(replies) != 1:
            raise RuntimeError("wall replies differ")
        print(hashlib.sha256(replies.pop()).hexdigest()[:16], end=" ")
        print(f"{count} identical replies in {perf_counter() - start:.2f}s, "
              f"RSS with idle pool {before:.1f} -> {resident_mib():.1f} MiB")


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        measure(Path(root))

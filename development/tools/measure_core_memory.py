"""Measure the resident pool after concurrent, synthetic HA inventory reads."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from threading import Barrier
from time import perf_counter

from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter
from measure_wall_memory import resident_mib


def measure() -> None:
    raw = json.dumps([
        {"entity_id": f"light.test_{index}", "state": "on" if index % 2 else "off",
         "attributes": {"friendly_name": f"Lamp {index}", "description": "x" * 640}}
        for index in range(2400)
    ]).encode()
    assert len(raw) < 2 * 1024 * 1024
    barrier = Barrier(12, timeout=30)

    def read(index: int) -> bytes:
        barrier.wait()
        snapshot = HomeAssistantAdminAdapter._project_household([], [], [], json.loads(raw))
        result = HomeAssistantAdminAdapter._household_page(
            snapshot, section="entities", query="entity_id=light.test_171",
            fields=["entity_id", "state"], domain="light", limit=1)
        assert result["items"] == [{"entity_id": "light.test_171", "state": "on"}]
        result.pop("captured_at")
        return json.dumps(result, sort_keys=True).encode()

    with ThreadPoolExecutor(max_workers=barrier.parties) as pool:
        start = perf_counter()
        before = resident_mib()
        count = barrier.parties * 5
        replies = set(pool.map(read, range(count)))
        if len(replies) != 1:
            raise RuntimeError("inventory replies differ")
        print(hashlib.sha256(replies.pop()).hexdigest()[:16], end=" ")
        print(f"{count} identical replies in {perf_counter() - start:.2f}s, "
              f"RSS with idle pool {before:.1f} -> {resident_mib():.1f} MiB")


if __name__ == "__main__":
    measure()

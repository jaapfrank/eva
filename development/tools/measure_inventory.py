"""On Linux run each mode separately. Pipe fixture into the Rust release example too."""
import hashlib
import json
from pathlib import Path
import sys
from time import perf_counter


def measure(mode: str) -> None:
    if mode == "fixture":
        json.dump([
            {"entity_id": f"light.test_{index}", "state": "on" if index % 2 else "off",
             "attributes": {"friendly_name": f"Lamp 💡 {index}", "description": "x" * 640}}
            for index in range(2200)
        ], sys.stdout, ensure_ascii=False)
        return
    if mode == "wall":
        from eva.operations.wall_dashboard import _wall_states as decode
        decode(b"[]")
    elif mode == "stdlib":
        decode = json.loads
    else:
        raise ValueError("use fixture, wall or stdlib")
    raw = sys.stdin.buffer.read()
    start = perf_counter()
    digest = hashlib.sha256()
    for _ in range(100):
        for row in decode(raw):
            for value in (row["entity_id"], row["state"], row["attributes"]["friendly_name"]):
                digest.update(value.encode())
                digest.update(b"\0")
    elapsed = perf_counter() - start
    memory = Path("/proc/self/smaps_rollup").read_text().splitlines()
    pss = next(line for line in memory if line.startswith("Pss:"))
    print(f"{digest.hexdigest()} {mode} {elapsed:.3f}s {pss}")


if __name__ == "__main__":
    measure(sys.argv[1])

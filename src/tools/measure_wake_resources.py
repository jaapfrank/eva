"""Measure Eva wake processes over an explicit Linux interval, without recording audio."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path
import time
from typing import Any


@dataclass(frozen=True)
class ProcessSample:
    cpu_ticks: int
    start_ticks: int
    rss_pages: int


def parse_proc_stat(line: str) -> ProcessSample:
    # Field 2 is a name in parentheses and may itself contain spaces or ')'.
    _, sep, tail = line.rpartition(")")
    fields = tail.split()
    if not sep or len(fields) < 22 or fields[0] in {"Z", "X"}:
        raise ValueError("Process data is missing or the process exited.")
    sample = ProcessSample(int(fields[11]) + int(fields[12]), int(fields[19]), int(fields[21]))
    if sample.cpu_ticks < 0 or sample.start_ticks < 0 or sample.rss_pages < 0:
        raise ValueError("Invalid process counters.")
    return sample


def read_sample(pid: int) -> ProcessSample:
    return parse_proc_stat((Path("/proc") / str(pid) / "stat").read_text())


def measure_interval(
    roles: Mapping[str, tuple[int, ...]],
    *,
    seconds: float,
    interval: float = 0.25,
    sample: Callable[[int], ProcessSample] = read_sample,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    pids = [pid for selected in roles.values() for pid in selected]
    if not roles.get("decoder") or len(set(pids)) != len(pids) or any(pid <= 0 for pid in pids):
        raise ValueError("Supply the decoder and use distinct positive process IDs.")
    if seconds <= 0 or interval <= 0:
        raise ValueError("Measurement times must be positive.")
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    mib_per_page = os.sysconf("SC_PAGE_SIZE") / 1048576
    initial = {pid: sample(pid) for pid in pids}
    started = now()
    deadline = started + seconds
    peaks = {role: sum(initial[pid].rss_pages for pid in ids) for role, ids in roles.items()}
    last = initial
    samples = 1
    while now() < deadline:
        sleep(max(0.0, min(interval, deadline - now())))
        current = {pid: sample(pid) for pid in pids}
        if any(current[pid].start_ticks != initial[pid].start_ticks or
               current[pid].cpu_ticks < last[pid].cpu_ticks for pid in pids):
            raise ValueError("A process restarted during the interval; result unavailable.")
        for role, ids in roles.items():
            peaks[role] = max(peaks[role], sum(current[pid].rss_pages for pid in ids))
        last = current
        samples += 1
    elapsed = now() - started
    if elapsed < seconds or samples < 2:
        raise ValueError("A full measurement interval is unavailable.")
    metrics: dict[str, Any] = {}
    for role, ids in roles.items():
        total_ticks = sum(last[pid].cpu_ticks - initial[pid].cpu_ticks for pid in ids)
        metrics[role] = {
            "cpu_pct_single_core": round(total_ticks / ticks_per_second / elapsed * 100, 2),
            "peak_sampled_rss_mib": round(peaks[role] * mib_per_page, 1),
            "process_count": len(ids),
        } if ids else None
    decoder_ticks = sum(last[pid].cpu_ticks - initial[pid].cpu_ticks for pid in roles["decoder"])
    within = decoder_ticks / ticks_per_second / elapsed * 100 < 5
    within = within and peaks["decoder"] * mib_per_page < 60
    return {
        "elapsed_seconds": round(elapsed, 2),
        "sample_count": samples,
        "decoder_target_met": within,
        "decoder_target": {"cpu_pct_single_core_below": 5, "peak_sampled_rss_mib_below": 60},
        "processes": metrics,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("quiet", "background"), required=True,
                        help="Label the actual conditions; does not start audio.")
    parser.add_argument("--decoder-pid", type=int, action="append", required=True)
    parser.add_argument("--caller-pid", type=int, action="append", default=[])
    parser.add_argument("--browser-pid", type=int, action="append", default=[])
    parser.add_argument("--seconds", type=int, choices=range(5, 121), default=30, metavar="5–120")
    args = parser.parse_args(argv)
    roles = {"decoder": tuple(args.decoder_pid), "caller": tuple(args.caller_pid), "browser": tuple(args.browser_pid)}
    try:
        report = measure_interval(roles, seconds=args.seconds)
    except (OSError, ValueError, IndexError):
        print(json.dumps({"phase": args.phase, "status": "unavailable",
                          "reason": "Could not read stable process counters for the full interval."}))
        return 2
    print(json.dumps({"phase": args.phase, "status": "measured", **report}, indent=2))
    return 0 if report["decoder_target_met"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

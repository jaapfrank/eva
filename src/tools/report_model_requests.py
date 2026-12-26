"""Aggregate Eva's ordered, content-free transport records from standard input.

journalctl -u eva2-local-core -u eva2-local-worker -o cat --since today \
    | python3 src/tools/report_model_requests.py

Each known cache ratio uses only requests with both measurements. Growth pairs
the last phase-zero request with the immediately following phase-one request
of the same run and model. A missing first phase-one measurement is not replaced
by a later retry. Use one chronological export without overlapping windows.
phase_one_by_catalog measures cache hits and input growth on that same request.
Read the joint hit count against cache_known_below_1500. Without eligible cache data
it stays unknown, even when other requests report a hit.
Changes to membership or order may coincide with definition changes. A definition
change means the body differed while membership and order stayed the same.
Only the 1,024 most recent groups are retained for pairing and deduplication.
"""
from collections import OrderedDict
from collections.abc import Iterable
import json
import sys
from typing import Any, TypeGuard


def _count(value: Any) -> TypeGuard[int]:
    return type(value) is int and 0 <= value < 2**63


def _bucket() -> dict[str, Any]:
    return dict.fromkeys((
        "requests", "usage_known", "input_tokens", "output_tokens", "cache_known",
        "cache_hits", "cache_measured_input_tokens", "cached_input_tokens",
        "duration_known", "duration_ms_sum", "catalog_compared", "catalog_changed",
    ), 0)


def _add(row: dict[str, Any], bucket: dict[str, Any]) -> None:
    bucket["requests"] += 1
    incoming, outgoing, cached = (row.get(k) for k in ("input_tokens", "output_tokens", "cached_input_tokens"))
    if _count(incoming) and _count(outgoing):
        bucket["usage_known"] += 1
        bucket["input_tokens"] += incoming
        bucket["output_tokens"] += outgoing
        if _count(cached) and cached <= incoming:
            bucket["cache_known"] += 1
            bucket["cache_hits"] += int(cached > 0)
            bucket["cached_input_tokens"] += cached
            bucket["cache_measured_input_tokens"] += incoming
    duration = row.get("duration_ms")
    if _count(duration):
        bucket["duration_known"] += 1
        bucket["duration_ms_sum"] += duration
    change = row.get("tools_changed")
    if _count(change) and change <= 1:
        bucket["catalog_compared"] += 1
        bucket["catalog_changed"] += change


def _catalog_change(row: dict[str, Any]) -> str:
    changed, members, order = (row.get(k) for k in ("tools_changed", "tool_set_changed", "tool_order_changed"))
    if any(v is not None and not (_count(v) and v <= 1) for v in (changed, members, order)):
        return "unknown"
    if changed == 0 and not members and not order:
        return "unchanged"
    if changed == 1:
        if members == 1 and order is None:
            return "membership_changed"
        if members == 0 and order is not None:
            return "order_changed" if order else "definition_changed"
    return "unknown"


def _add_pair(row: dict[str, Any], bucket: dict[str, Any], growth: int) -> None:
    hits, known = bucket["cache_hits"], bucket["cache_known"]
    _add(row, bucket)
    peak = bucket["maximum_growth_tokens"]
    bucket["maximum_growth_tokens"] = growth if peak is None else max(peak, growth)
    if growth < 1500:
        bucket["growth_below_1500"] += 1
        bucket["cache_known_below_1500"] += bucket["cache_known"] - known
        bucket["cache_hit_and_growth_below_1500"] += bucket["cache_hits"] - hits


def summarize(lines: Iterable[str]) -> dict[str, Any]:
    buckets = {key: _bucket() for key in ("all", "initial", "follow_up")}
    by_catalog = {
        key: dict(_bucket(), maximum_growth_tokens=None, growth_below_1500=0,
                  cache_known_below_1500=0, cache_hit_and_growth_below_1500=0)
        for key in ("unchanged", "membership_changed", "order_changed", "definition_changed", "unknown")
    }
    recent: OrderedDict[int, tuple[int, int, int | None, str | None]] = OrderedDict()
    pairs = passed = skipped = duplicates = evictions = 0
    peak = None
    for line in lines:
        if len(line) > 16384 or "eva_model_transport" not in line:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("event") != "eva_model_transport":
            continue
        group, index, phase = (row.get(k) for k in ("request_group", "request_index", "phase_index"))
        if not (_count(group) and _count(index) and index > 0 and _count(phase)):
            skipped += 1
            continue
        previous = recent.get(group)
        if previous is not None and (index <= previous[0] or phase < previous[1]):
            duplicates += 1
            continue
        incoming = row.get("input_tokens")
        if not _count(incoming) or not _count(row.get("output_tokens")):
            incoming = None
        model = row.get("model")
        if not isinstance(model, str) or not 1 <= len(model) <= 64:
            model = None
        if (phase == 1 and previous is not None and previous[0] + 1 == index and previous[1] == 0
                and previous[2] is not None and incoming is not None and model and previous[3] == model):
            growth = incoming - previous[2]
            peak = growth if peak is None else max(peak, growth)
            pairs += 1
            passed += int(growth < 1500)
            _add_pair(row, by_catalog[_catalog_change(row)], growth)
        recent[group] = index, phase, incoming, model
        recent.move_to_end(group)
        if len(recent) > 1024:
            recent.popitem(last=False)
            evictions += 1
        _add(row, buckets["all"])
        _add(row, buckets["initial" if phase == 0 else "follow_up"])
    for counts in (*buckets.values(), *by_catalog.values()):
        if "cache_known_below_1500" in counts and not counts["cache_known_below_1500"]:
            counts["cache_hit_and_growth_below_1500"] = None
        denominator = counts["cache_measured_input_tokens"]
        counts["cache_read_percent"] = round(100 * counts["cached_input_tokens"] / denominator, 2) if denominator else None
        for field in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_measured_input_tokens",
                      "cache_hits", "duration_ms_sum", "catalog_changed"):
            coverage = ("cache_known" if field.startswith("cache") else "duration_known" if field.startswith("duration")
                        else "catalog_compared" if field.startswith("catalog") else "usage_known")
            if not counts[coverage]:
                counts[field] = None
    return {**buckets, "phase_one_by_catalog": by_catalog, "groups_evicted": evictions, "unscoped_records": skipped, "duplicate_or_out_of_order": duplicates,
            "phase_one_pairs": pairs, "growth_below_1500": passed, "maximum_growth_tokens": peak}


if __name__ == "__main__":
    print(json.dumps(summarize(sys.stdin), indent=2))

"""Aggregate Eva's ordered, content-free transport records from standard input.

journalctl -u eva2-local-core -u eva2-local-worker -o cat --since today \
    | python3 src/tools/report_model_requests.py

Each known cache ratio uses only requests with both measurements. Growth pairs
the last phase-zero request with the immediately following phase-one request
of the same run, recognized model and route. A missing first phase-one measurement is not replaced
by a later retry. Use one chronological export without overlapping windows.
phase_one_by_catalog measures cache hits and input growth on that same request.
Read the joint hit count against cache_known_below_1500. Without eligible cache data
it stays unknown, even when other requests report a hit.
Changes to membership or order may coincide with definition changes. A definition
change means the body differed while membership and order stayed the same.
by_model_route separates initial and follow-up dispatches. Durations measure
the complete transport request, not first output or wall-clock time per task.
phase_one_exclusions counts adjacent transitions with known usage excluded
by identity. A model change takes precedence when both dimensions change.
instruction_characters counts Unicode code points on the outgoing request.
model_phases covers adapter execution including retries, excluding external tools
between phases. completed_turns counts normal conversation returns with dispatches.
completed_turn_transport includes only turns with the full ordered range of
request indices before the turn record. Gaps, duplicates before completion, impossible phase totals and evicted groups are unmatched.
Transport totals include retries and do not measure end-to-end response time.
Successful phases include tool calls. Neither counter establishes delivery.
Transport pairing keeps 1,024 recent groups. Phase and turn summaries share
a separate duplicate filter covering the last 1,024 accepted summaries.
"""
from collections import OrderedDict
from collections.abc import Iterable
import json
import sys
from typing import Any, TypeGuard


# Standalone journal reader. Never echo log strings or create unbounded labels.
_MODELS = ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-6-sol",
           "gpt-6-luna", "gpt-6.2-sol", "gpt-6.2-luna", "gpt-5.4-mini")
_ROUTES = ("sdk", "direct", "research")


def _identity(row: dict[str, Any]) -> tuple[str, str] | None:
    model, route = row.get("model"), row.get("route")
    if model in _MODELS and route in _ROUTES:
        return model, route
    return None


def _count(value: Any) -> TypeGuard[int]:
    return type(value) is int and 0 <= value < 2**63


def _bucket() -> dict[str, Any]:
    return dict.fromkeys((
        "requests", "usage_known", "input_tokens", "output_tokens", "cache_known",
        "cache_hits", "cache_measured_input_tokens", "cached_input_tokens",
        "instructions_known", "instruction_characters_sum",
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
    characters = row.get("instruction_characters")
    if _count(characters):
        bucket["instructions_known"] += 1
        bucket["instruction_characters_sum"] += characters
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


def _pair_bucket() -> dict[str, Any]:
    return dict(_bucket(), maximum_growth_tokens=None, growth_below_1500=0,
                cache_known_below_1500=0, cache_hit_and_growth_below_1500=0)


def _transport() -> dict[str, dict[str, Any]]:
    return dict(initial=_bucket(), follow_up=_bucket(), phase_one=_pair_bucket())


def _merge_turn(total: dict[str, dict[str, Any]], part: dict[str, dict[str, Any]]) -> None:
    for stage, counts in part.items():
        target = total[stage]
        for key, value in counts.items():
            if key == "maximum_growth_tokens":
                if value is not None and (target[key] is None or value > target[key]):
                    target[key] = value
            else:
                target[key] += value


def _add_summary(row: dict[str, Any], recent: OrderedDict[tuple[str, int, int], None],
                 phases: dict[str, dict[str, int]], turns: dict[str, int]) -> None:
    event, group, requests = (row.get(k) for k in ("event", "request_group", "requests"))
    if not (_count(group) and _count(requests) and requests > 0):
        return
    if event == "eva_model_turn":
        count = row.get("completed_phases")
        if not _count(count) or count > requests or (event, group, 0) in recent:
            return
        recent[event, group, 0] = None
        turns["turns"] += 1
        turns["requests"] += requests
        turns["completed_phases"] += count
    elif event == "eva_model_phase":
        phase, duration, ok = (row.get(k) for k in ("phase_index", "duration_ms", "completed"))
        if not (_count(phase) and _count(duration) and _count(ok) and ok <= 1):
            return
        if (event, group, phase) in recent:
            return
        recent[event, group, phase] = None
        bucket = phases["initial" if phase == 0 else "follow_up"]
        bucket["phases"] += 1
        bucket["failed"] += 1 - ok
        bucket["requests"] += requests
        bucket["duration_ms_sum"] += duration
    if len(recent) > 1024:
        recent.popitem(last=False)


def summarize(lines: Iterable[str]) -> dict[str, Any]:
    summaries: OrderedDict[tuple[str, int, int], None] = OrderedDict()
    phases = {k: dict(phases=0, failed=0, requests=0, duration_ms_sum=0) for k in ("initial", "follow_up")}
    pending: dict[int, tuple[dict[str, dict[str, Any]], int]] = {}
    linked = _transport()
    matched = 0
    turns = dict(turns=0, requests=0, completed_phases=0)
    buckets = {key: _bucket() for key in ("all", "initial", "follow_up")}
    by_catalog = {
        key: _pair_bucket()
        for key in ("unchanged", "membership_changed", "order_changed", "definition_changed", "unknown")
    }
    groups: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    exclusions = dict(route_change=0, model_change=0, unknown=0)
    unclassified = 0
    recent: OrderedDict[int, tuple[int, int, int | None, tuple[str, str] | None]] = OrderedDict()
    pairs = passed = skipped = duplicates = evictions = 0
    peak = None
    for line in lines:
        if len(line) > 16384 or "eva_model_" not in line:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        if row.get("event") != "eva_model_transport":
            before = turns["turns"]
            _add_summary(row, summaries, phases, turns)
            if turns["turns"] > before:
                group = row["request_group"]
                candidate = pending.pop(group, None)
                if candidate is not None:
                    part, observed = candidate
                    if (part["initial"]["requests"] + part["follow_up"]["requests"] == row["requests"]
                            and row["completed_phases"] <= observed):
                        _merge_turn(linked, part)
                        matched += 1
            continue
        group, index, phase = (row.get(k) for k in ("request_group", "request_index", "phase_index"))
        if not (_count(group) and _count(index) and index > 0 and _count(phase)):
            skipped += 1
            continue
        previous = recent.get(group)
        if previous is not None and (index <= previous[0] or phase < previous[1]):
            pending.pop(group, None)
            duplicates += 1
            continue
        incoming = row.get("input_tokens")
        if not _count(incoming) or not _count(row.get("output_tokens")):
            incoming = None
        identity = _identity(row)
        stage = "initial" if phase == 0 else "follow_up"
        # Only a contiguous sequence starting at one can ever match a turn.
        if index == 1:
            pending[group] = _transport(), 0
        elif previous is None or index != previous[0] + 1:
            pending.pop(group, None)
        candidate = pending.get(group)
        part = None
        if candidate is not None:
            part, observed = candidate
            pending[group] = part, observed + int(previous is None or phase != previous[1])
            _add(row, part[stage])
        if identity is None:
            unclassified += 1
        else:
            if identity not in groups:
                groups[identity] = _transport()
            _add(row, groups[identity][stage])
        if (phase == 1 and previous is not None and previous[0] + 1 == index and previous[1] == 0
                and previous[2] is not None and incoming is not None):
            prior = previous[3]
            if identity is None or prior is None:
                exclusions["unknown"] += 1
            elif prior[0] != identity[0]:
                exclusions["model_change"] += 1
            elif prior[1] != identity[1]:
                exclusions["route_change"] += 1
            else:
                growth = incoming - previous[2]
                peak = growth if peak is None else max(peak, growth)
                pairs += 1
                passed += int(growth < 1500)
                _add_pair(row, by_catalog[_catalog_change(row)], growth)
                _add_pair(row, groups[identity]["phase_one"], growth)
                if part is not None:
                    _add_pair(row, part["phase_one"], growth)
        recent[group] = index, phase, incoming, identity
        recent.move_to_end(group)
        if len(recent) > 1024:
            evicted, _ = recent.popitem(last=False)
            pending.pop(evicted, None)
            evictions += 1
        _add(row, buckets["all"])
        _add(row, buckets[stage])
    grouped = (bucket for part in groups.values() for bucket in part.values())
    for counts in (*buckets.values(), *by_catalog.values(), *linked.values(), *grouped):
        if "cache_known_below_1500" in counts and not counts["cache_known_below_1500"]:
            counts["cache_hit_and_growth_below_1500"] = None
        if not counts["instructions_known"]:
            counts["instruction_characters_sum"] = None
        denominator = counts["cache_measured_input_tokens"]
        counts["cache_read_percent"] = round(100 * counts["cached_input_tokens"] / denominator, 2) if denominator else None
        for field in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_measured_input_tokens",
                      "cache_hits", "duration_ms_sum", "catalog_changed"):
            coverage = ("cache_known" if field.startswith("cache") else "duration_known" if field.startswith("duration")
                        else "catalog_compared" if field.startswith("catalog") else "usage_known")
            if not counts[coverage]:
                counts[field] = None
    parts = [dict(model=m, route=r, **groups[m, r]) for m, r in sorted(groups)]
    return {**buckets, "model_phases": phases, "completed_turns": turns,
            "completed_turn_transport": dict(matched_turns=matched, unmatched_turns=turns["turns"] - matched, **linked),
            "phase_one_by_catalog": by_catalog, "by_model_route": parts,
            "phase_one_exclusions": exclusions, "unclassified_requests": unclassified,
            "groups_evicted": evictions, "unscoped_records": skipped, "duplicate_or_out_of_order": duplicates,
            "phase_one_pairs": pairs, "growth_below_1500": passed, "maximum_growth_tokens": peak}


if __name__ == "__main__":
    print(json.dumps(summarize(sys.stdin), indent=2))

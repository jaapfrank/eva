"""Request-local receipt selection. Never use an engine failure as a retry signal."""

from __future__ import annotations

import bisect
from collections.abc import Callable
import hashlib
from importlib import import_module
import json
from typing import Any

from eva.contracts.canonical_json import canonical_json_bytes


def _load():
    try:
        native = import_module("eva_dialogue_rs")
    except ModuleNotFoundError as error:
        if error.name != "eva_dialogue_rs":
            raise
        return None
    version = getattr(native, "CONTEXT_SELECTION_VERSION", None)
    if version is None:
        return None
    if (
        native.INTERFACE_VERSION != 2
        or version != 1
        or not callable(getattr(native, "receipt_slice_candidates", None))
        or not callable(getattr(native, "rank_working_reads", None))
    ):
        raise ImportError("Incompatible Eva receipt selection library")
    return native


_engine = _load()
MODES = ("literal_string_slice_v1", "json_escape_string_slice_v1", "json_unescape_string_slice_v1")
Span = tuple[int, int, int, int, int, int]
Page = tuple[int, int, int, str]
Read = tuple[int, str, bool, list[Page]]
Measure = Callable[[list[int]], tuple[int, list[int]]]


def overlap(left: str, right: str) -> tuple[int, int, int]:
    best = (0, 0, 0)
    maximum_overlap = min(len(left), len(right))
    # Seeds only find candidates; the whole matched span is compared.
    # Missing a shorter overlap leaves its exact text literal.
    for position in range(0, len(right) - 63, 64):
        if best[1] <= position and position + 64 <= best[1] + best[2]:
            continue
        seed = right[position : position + 64]
        found = left.find(seed)
        while found >= 0:
            source_start, target_start = found, position
            while (
                source_start and target_start and left[source_start - 1] == right[target_start - 1]
            ):
                source_start -= 1
                target_start -= 1
            end = 64
            while (
                found + end < len(left)
                and position + end < len(right)
                and left[found + end] == right[position + end]
            ):
                end += 1
            size = found + end - source_start
            if size > best[2]:
                best = (source_start, target_start, size)
                # No later match can be longer; ties retain this first match.
                if size == maximum_overlap:
                    return best
            found = left.find(seed, found + 1)
    return best


def boundaries(text: str) -> list[int]:
    points = [0]
    for character in text:
        points.append(points[-1] + len(json.dumps(character, ensure_ascii=False)[1:-1]))
    return points


def _python_slices(value: str, sources: list[str]) -> list[Span]:
    spans: list[Span] = []
    for index, previous in enumerate(sources):
        for mode_id, mode in enumerate(MODES):
            prior = (
                json.dumps(previous, ensure_ascii=False)[1:-1]
                if mode == "json_escape_string_slice_v1"
                else previous
            )
            target = (
                json.dumps(value, ensure_ascii=False)[1:-1]
                if mode == "json_unescape_string_slice_v1"
                else value
            )
            start, target_start, size = overlap(prior, target)
            if not size:
                continue
            end, target_end = start + size, target_start + size
            if mode == "json_escape_string_slice_v1":
                points = boundaries(previous)
                source_start = bisect.bisect_left(points, start)
                source_end = bisect.bisect_right(points, end) - 1
                target_start += points[source_start] - start
                target_end -= end - points[source_end]
            elif mode == "json_unescape_string_slice_v1":
                points = boundaries(value)
                logical_start = bisect.bisect_left(points, target_start)
                logical_end = bisect.bisect_right(points, target_end) - 1
                source_start = start + points[logical_start] - target_start
                source_end = end - (target_end - points[logical_end])
                target_start, target_end = logical_start, logical_end
            else:
                source_start, source_end = start, end
            spans.append((index, mode_id, source_start, source_end, target_start, target_end))
    return spans


def literal_view(value: str, literals: dict[str, tuple[str, dict[str, Any]]]) -> Any:
    """Compare whole reconstructed literals before emitting any reference."""
    if not literals or len(canonical_json_bytes(value)) < 66:
        return value
    items = list(literals.values())
    sources = [previous for previous, _ in items]
    spans = (
        _python_slices(value, sources)
        if _engine is None
        else _engine.receipt_slice_candidates(value, sources)
    )
    best: Any = value
    for index, mode_id, source_start, source_end, target_start, target_end in spans:
        previous, reference = items[index]
        mode = MODES[mode_id]
        if target_start >= target_end:
            continue
        text = value[target_start:target_end]
        literal = previous[source_start:source_end]
        if mode == "json_escape_string_slice_v1":
            literal = json.dumps(literal, ensure_ascii=False)[1:-1]
        elif mode == "json_unescape_string_slice_v1":
            try:
                literal = json.loads('"' + literal + '"')
            except ValueError:
                continue
        if literal != text:
            continue
        # The earlier call/pointer already belongs to this validated
        # request. Raw receipt/source hashes remain bound server-side.
        fragment = {
            "model_view_call_id": reference["model_view_call_id"],
            "model_view_reference": reference["model_view_reference"],
            "model_view_fragment_encoding": mode,
            "start": source_start,
            "characters": source_end - source_start,
            "fragment_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }
        parts = ([value[:target_start]] if target_start else []) + [fragment]
        if target_end < len(value):
            parts.append(value[target_end:])
        candidate = {
            "model_view_encoding": "json_string_fragments_v1",
            "parts": parts,
            "string_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
        }
        if len(canonical_json_bytes(candidate)) < len(canonical_json_bytes(best)):
            best = candidate
    return best


def _covered(page: Page, coverage: dict[int, list[Page]]) -> bool:
    group, offset, end, text = page
    cursor = offset
    while cursor < end:
        prior = (p for p in coverage.get(group, ()) if p[1] <= cursor < p[2])
        earlier = max(prior, key=lambda p: p[2], default=None)
        if earlier is None:
            return False
        stop = min(end, earlier[2])
        if (
            text[cursor - offset : stop - offset]
            != earlier[3][cursor - earlier[1] : stop - earlier[1]]
        ):
            return False
        cursor = stop
    return True


def rank_working_reads(
    rows: list[Read],
    origins: dict[str, tuple[bytes, int]],
    boundary: int | None,
    authored: set[int],
    measure: Measure,
) -> list[int]:
    """Restore individual observed pages by source recency and remaining space."""
    if _engine is not None:
        return _engine.rank_working_reads(rows, origins, boundary, authored, measure)
    newest: dict[bytes, int] = {}
    last_read: dict[str, int] = {}
    coverage: dict[int, list[Page]] = {}
    pending = []
    for position, reader, selected, pages in rows:
        last_read[reader] = max(last_read.get(reader, -1), position)
        if reader in origins:
            operation, start = origins[reader]
            newest[operation] = max(newest.get(operation, -1), start)
        if all(_covered(page, coverage) for page in pages):
            continue
        for page in pages:
            coverage.setdefault(page[0], []).append(page)
        if not selected and reader in origins:
            pending.append((position, reader))
    if not pending:
        return []
    last_source = max(last_read, key=last_read.__getitem__)
    eligible: list[tuple[int, int]] = []
    for position, reader in pending:
        operation, start = origins[reader]
        if start != newest[operation]:
            continue
        if boundary is not None and position not in authored:
            if last_read[last_source] > boundary:
                if position <= boundary:
                    continue
            elif reader != last_source:
                continue
        eligible.append((last_read[reader], position))
    if not eligible:
        return []
    ordered = [position for _, position in sorted(eligible, reverse=True)]
    space, costs = measure(ordered)
    admitted = []
    for position, cost in zip(ordered, costs, strict=True):
        if cost <= space:
            admitted.append(position)
            space -= cost
    return admitted

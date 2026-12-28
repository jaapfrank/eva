"""Request-local receipt selection. Never use an engine failure as a retry signal."""

from __future__ import annotations

import bisect
from collections.abc import Callable
import hashlib
from importlib import import_module
import json
from typing import TYPE_CHECKING, Any

from eva.contracts.canonical_json import canonical_json_bytes

if TYPE_CHECKING:
    from eva.application.conversation import ConversationActionReceipt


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
    index_version = getattr(native, "RECEIPT_INDEX_VERSION", None)
    if index_version is not None and (
        index_version != 1
        or not callable(getattr(native, "ReceiptIndex", None))
        or not callable(getattr(native, "literal_view", None))
    ):
        raise ImportError("Incompatible Eva receipt index library")
    plan_version = getattr(native, "CONTEXT_PLAN_VERSION", None)
    if plan_version is not None and (
        plan_version != 1 or any(not callable(getattr(native, name, None)) for name in (
            "research_checkpoint_due", "saved_work_progress", "progress_snapshots",
            "context_selection_rows", "working_artifact_page_calls", "deferred_read_index",
        ))
    ):
        raise ImportError("Incompatible Eva context planner")
    render_version = getattr(native, "RECEIPT_RENDER_VERSION", None)
    if render_version is not None and (
        render_version != 1 or index_version != 1 or any(
            not callable(getattr(native, name, None))
            for name in ("receipt_projection", "render_receipts", "referenced_calls")
        )
    ):
        raise ImportError("Incompatible Eva receipt renderer")
    input_version = getattr(native, "RECEIPT_INPUT_VERSION", None)
    if input_version is not None and (
        input_version != 1 or render_version != 1
        or not callable(getattr(native, "receipt_pairs", None))
        or not callable(getattr(native, "receipt_phase_input", None))
    ):
        raise ImportError("Incompatible Eva receipt input library")
    working_version = getattr(native, "WORKING_CONTEXT_VERSION", None)
    if working_version is not None and (
        working_version != 1 or input_version != 1 or plan_version != 1
        or not callable(getattr(native, "retain_working_reads", None))
    ):
        raise ImportError("Incompatible Eva working context library")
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
    if _engine is not None and getattr(_engine, "RECEIPT_INDEX_VERSION", None) == 1:
        return _engine.literal_view(value, literals, canonical_json_bytes, hashlib.sha256)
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


def literal_index():
    """Choose one request-local index before processing any receipts."""
    if _engine is not None and getattr(_engine, "RECEIPT_INDEX_VERSION", None) == 1:
        return _engine.ReceiptIndex(canonical_json_bytes, hashlib.sha256)
    return _LiteralIndex()


class _LiteralIndex:
    """Compatibility path for source installs and older native libraries."""

    def __init__(self) -> None:
        self.literals: dict[str, tuple[bytes, dict[str, Any]]] = {}
        self.slice_literals: dict[str, tuple[str, dict[str, Any]]] = {}

    def _compress(self, value: Any, path: str, anchors: set[str]) -> Any:
        if any(path == anchor or path.startswith(anchor + "/")
               or anchor.startswith(path + "/") for anchor in anchors):
            return value
        if isinstance(value, (dict, list, str)):
            encoded = canonical_json_bytes(value)
            digest = hashlib.sha256(encoded).hexdigest()
            found = self.literals.get(digest)
            if found is not None and found[0] == encoded:
                reference = found[1]
                if len(canonical_json_bytes(reference)) < len(encoded):
                    return reference
        if isinstance(value, dict):
            if "model_view_reference" in value:
                return value
            return {key: self._compress(item, path + "/" + key.replace("~", "~0").replace("/", "~1"), anchors)
                    for key, item in value.items()}
        if isinstance(value, list):
            return [self._compress(item, f"{path}/{index}", anchors) for index, item in enumerate(value)]
        return value

    def encoded_string_view(self, value: Any) -> Any:
        if isinstance(value, dict):
            if "model_view_reference" in value or "model_view_encoding" in value:
                return value
            return {key: self.encoded_string_view(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.encoded_string_view(item) for item in value]
        if not isinstance(value, str):
            return value
        parts: list[Any] = [value]
        # Saved JSON text can repeat escaped literal code or observations.
        # Encode that text with exact earlier strings, preserving every byte.
        strings = []
        for encoded, reference in self.literals.values():
            literal = json.loads(encoded)
            if isinstance(literal, str):
                escaped = json.dumps(literal, ensure_ascii=False)[1:-1]
                strings.append((escaped, reference))
        for escaped, reference in sorted(strings, key=lambda item: len(item[0]), reverse=True):
            replacement = {**reference, "model_view_fragment_encoding": "json_escape_content_v1"}
            if not escaped or len(canonical_json_bytes(replacement)) >= len(escaped.encode("utf-8")):
                continue
            next_parts = []
            for part in parts:
                if not isinstance(part, str) or escaped not in part:
                    next_parts.append(part)
                    continue
                fragments = part.split(escaped)
                for index, fragment in enumerate(fragments):
                    if index:
                        next_parts.append(replacement)
                    if fragment:
                        next_parts.append(fragment)
            parts = next_parts
        if not any(isinstance(part, dict) for part in parts):
            return value
        view = {
            "model_view_encoding": "json_string_fragments_v1",
            "parts": parts,
            "string_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
        }
        return view if len(canonical_json_bytes(view)) < len(canonical_json_bytes(value)) else value

    def retain(self, value: Any, path: str, call_id: str, receipt_sha: str, slice_source: bool) -> bool:
        if isinstance(value, dict) and "model_view_reference" in value:
            return False
        literal = True
        if isinstance(value, dict):
            for key, item in value.items():
                pointer = key.replace("~", "~0").replace("/", "~1")
                literal = self.retain(item, f"{path}/{pointer}", call_id, receipt_sha, slice_source) and literal
        elif isinstance(value, list):
            for index, item in enumerate(value):
                literal = self.retain(item, f"{path}/{index}", call_id, receipt_sha, slice_source) and literal
        if literal and path and isinstance(value, (dict, list, str)):
            encoded = canonical_json_bytes(value)
            digest = hashlib.sha256(encoded).hexdigest()
            reference: dict[str, Any] = {
                "model_view_call_id": call_id,
                "model_view_reference": path,
                "value_sha256": digest,
                "source_receipt_sha256": receipt_sha,
            }
            if len(canonical_json_bytes(reference)) < len(encoded):
                self.literals.setdefault(digest, (encoded, reference))
                if slice_source and isinstance(value, str):
                    self.slice_literals.setdefault(digest, (value, reference))
        return literal

    def literal_slice_view(self, value: Any) -> Any:
        """Encode exact overlap with visible earlier strings, in Unicode characters."""
        if isinstance(value, (dict, list, str)):
            encoded = canonical_json_bytes(value)
            found = self.literals.get(hashlib.sha256(encoded).hexdigest())
            if found is not None and found[0] == encoded:
                # Exact-value deduplication is cheaper and keeps literal anchors.
                return value
        if isinstance(value, dict):
            if "model_view_reference" in value or "model_view_encoding" in value:
                return value
            return {key: self.literal_slice_view(item)
                    if key == "text" or isinstance(item, (dict, list)) else item
                    for key, item in value.items()}
        if isinstance(value, list):
            return [self.literal_slice_view(item) for item in value]
        if not isinstance(value, str):
            return value

        return literal_view(value, self.slice_literals)

    def _find_anchors(self, value: Any, anchors: set[str]) -> None:
        if isinstance(value, dict):
            if "model_view_reference" in value and "model_view_call_id" not in value:
                pointer = value["model_view_reference"]
                if isinstance(pointer, str) and pointer.startswith("/"):
                    anchors.add(pointer)
            else:
                for item in value.values():
                    self._find_anchors(item, anchors)
        elif isinstance(value, list):
            for item in value:
                self._find_anchors(item, anchors)

    def compress(self, local: dict[str, Any]) -> dict[str, Any]:
        anchors: set[str] = set()
        self._find_anchors(local, anchors)
        # Keep every receipt's top-level status, scope and authority visible.
        return {
            key: self._compress(value, "/" + key.replace("~", "~0").replace("/", "~1"), anchors)
            for key, value in local.items()
        }


def planner():
    """Select the installed planner once per operation, before any adapter calls."""
    return _engine if getattr(_engine, "CONTEXT_PLAN_VERSION", None) == 1 else None


def research_checkpoint_due(receipts: tuple[ConversationActionReceipt, ...],
                             available_actions: tuple[str, ...]) -> bool:
    """Use the existing working notes before another long stateless read chain."""
    if (engine := planner()) is not None:
        return engine.research_checkpoint_due(receipts, available_actions)
    if "save_work_progress" not in available_actions or not receipts:
        return False

    def local_read(receipt: ConversationActionReceipt) -> bool:
        return (receipt.call.name == "use_connector_tool"
                and receipt.output.get("status") == "verified"
                and receipt.output.get("source") == "stored_connector_result"
                and receipt.output.get("external_state_verified") is False)

    if not local_read(receipts[-1]):
        return False
    last_checkpoint = next((i for i in range(len(receipts) - 1, -1, -1)
                            if receipts[i].call.name == "save_work_progress"
                            and receipts[i].output.get("status") == "verified"), None)
    # Only an already planned background task uses this checkpoint phase.
    # A short task, ordinary conversation, error or external effect retains
    # all its original choices. This changes neither grant nor action quota.
    return (last_checkpoint is not None
            and sum(local_read(r) for r in receipts[last_checkpoint + 1:]) >= 4)


def saved_work_progress(
    receipt: ConversationActionReceipt,
) -> tuple[int, frozenset[str]] | None:
    """Recognize the existing full-plan replacement receipt, never an effect."""
    if (engine := planner()) is not None:
        return engine.saved_work_progress(receipt)
    output, arguments = receipt.output, receipt.call.arguments
    revision = output.get("revision")
    steps = arguments.get("steps")
    if (receipt.call.name != "save_work_progress"
            or output.get("status") != "verified"
            or output.get("contract") != "EvaWorkProgressSaved/v1"
            or output.get("task_completion_verified") is not False
            or output.get("progress") != arguments
            or type(revision) is not int or revision < 1
            or not isinstance(steps, list) or not steps):
        return None
    ids: set[str] = set()
    for step in steps:
        key = step.get("id") if isinstance(step, dict) else None
        if not isinstance(key, str) or not key or key in ids:
            return None
        ids.add(key)
    return revision, frozenset(ids)


def progress_snapshots(receipts: tuple[ConversationActionReceipt, ...]):
    """Only a complete newer plan supersedes previous saved progress."""
    if (engine := planner()) is not None:
        return engine.progress_snapshots(receipts)
    snapshots = [(i, saved) for i, receipt in enumerate(receipts)
                 if (saved := saved_work_progress(receipt)) is not None]
    if not snapshots:
        return {}, None
    latest, (revision, step_ids) = snapshots[-1]
    if any(old_revision >= revision or not old_ids.issubset(step_ids)
           for _, (old_revision, old_ids) in snapshots[:-1]):
        return {}, None
    return {i: saved[0] for i, saved in snapshots}, (latest, revision)


def renderer():
    """Old binaries keep the Python projection and their existing index."""
    return _engine if getattr(_engine, "RECEIPT_RENDER_VERSION", None) == 1 else None


def _collect_calls(value: Any, protected: set[str]) -> None:
    if isinstance(value, dict):
        call_id = value.get("model_view_call_id")
        if isinstance(call_id, str):
            protected.add(call_id)
        for child in value.values():
            _collect_calls(child, protected)
    elif isinstance(value, list):
        for child in value:
            _collect_calls(child, protected)


def referenced_calls(view: dict[str, Any]) -> set[str]:
    if (engine := renderer()) is not None:
        return engine.referenced_calls(view)
    protected: set[str] = set()
    _collect_calls(view, protected)
    return protected


def input_engine():
    native = renderer()
    return native if getattr(native, "RECEIPT_INPUT_VERSION", None) == 1 else None


def input_pairs(adapter, receipts):
    """Build fresh arguments and views at each independent admission boundary."""
    if (engine := input_engine()) is not None:
        return engine.receipt_pairs(adapter, receipts, canonical_json_bytes, hashlib.sha256)
    views = adapter._receipt_model_views(receipts)
    arguments = tuple(
        adapter._receipt_arguments(receipt, ancestor=i + 1 < len(receipts))
        for i, receipt in enumerate(receipts)
    )
    return arguments, views


def phase_input(adapter, receipts, prompt: str) -> list[dict[str, Any]]:
    if receipts and (engine := input_engine()) is not None:
        return engine.receipt_phase_input(adapter, receipts, prompt, canonical_json_bytes, hashlib.sha256)
    items: list[dict[str, Any]] = [{"content": prompt, "role": "user", "type": "message"}]
    if not receipts:
        return items
    arguments, views = input_pairs(adapter, receipts)
    for receipt, args, view in zip(receipts, arguments, views, strict=True):
        items.extend(wire_pair(receipt, args, view))
    return items


def wire_pair(receipt, arguments, output) -> list[Any]:
    """One canonical call and result for both admission and cost estimates."""
    return [
        {"arguments": canonical_json_bytes(arguments).decode("utf-8"), "call_id": receipt.call.call_id,
         "name": receipt.call.name, "type": "function_call"},
        {"call_id": receipt.call.call_id, "output": canonical_json_bytes(output).decode("utf-8"),
         "type": "function_call_output"},
    ]


def working_engine():
    native = input_engine()
    return native if getattr(native, "WORKING_CONTEXT_VERSION", None) == 1 else None

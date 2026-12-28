"""Load the native request-local receipt engine before the first operation."""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
import hashlib
from importlib import import_module
from typing import TYPE_CHECKING, Any

from eva.contracts.canonical_json import canonical_json_bytes

if TYPE_CHECKING:
    from eva.application.conversation import ConversationActionReceipt


_FEATURES = {
    "CONTEXT_SELECTION_VERSION": ("receipt_slice_candidates", "rank_working_reads"),
    "RECEIPT_INDEX_VERSION": ("ReceiptIndex", "literal_view"),
    "CONTEXT_PLAN_VERSION": (
        "research_checkpoint_due", "saved_work_progress", "progress_snapshots",
        "context_selection_rows", "working_artifact_page_calls", "deferred_read_index",
    ),
    "RECEIPT_RENDER_VERSION": ("receipt_projection", "render_receipts", "referenced_calls"),
    "RECEIPT_INPUT_VERSION": ("receipt_pairs", "receipt_phase_input"),
    "WORKING_CONTEXT_VERSION": ("retain_working_reads",),
}


def _load():
    native = import_module("eva_dialogue_rs")
    if getattr(native, "INTERFACE_VERSION", None) != 2:
        raise ImportError("Incompatible Eva dialogue library")
    for version, functions in _FEATURES.items():
        if getattr(native, version, None) != 1 or any(
            not callable(getattr(native, name, None)) for name in functions
        ):
            raise ImportError(f"Incompatible Eva receipt library: {version}")
    return native


# Imports stay available to standalone installation tools. A request requires
# one complete engine, with no error-time replay of adapter calls.
planner = renderer = input_engine = working_engine = cache(_load)

Page = tuple[int, int, int, str]
Read = tuple[int, str, bool, list[Page]]
Measure = Callable[[list[int]], tuple[int, list[int]]]


def literal_view(value: str, literals: dict[str, tuple[str, dict[str, Any]]]) -> Any:
    return renderer().literal_view(value, literals, canonical_json_bytes, hashlib.sha256)


def rank_working_reads(
    rows: list[Read],
    origins: dict[str, tuple[bytes, int]],
    boundary: int | None,
    authored: set[int],
    measure: Measure,
) -> list[int]:
    return working_engine().rank_working_reads(rows, origins, boundary, authored, measure)


def literal_index():
    return renderer().ReceiptIndex(canonical_json_bytes, hashlib.sha256)


def research_checkpoint_due(
    receipts: tuple[ConversationActionReceipt, ...], available_actions: tuple[str, ...],
) -> bool:
    return planner().research_checkpoint_due(receipts, available_actions)


def saved_work_progress(receipt: ConversationActionReceipt) -> tuple[int, frozenset[str]] | None:
    return planner().saved_work_progress(receipt)


def progress_snapshots(receipts: tuple[ConversationActionReceipt, ...]):
    return planner().progress_snapshots(receipts)


def referenced_calls(view: dict[str, Any]) -> set[str]:
    return renderer().referenced_calls(view)


def input_pairs(adapter, receipts):
    """Build fresh arguments and views at each independent admission boundary."""
    return input_engine().receipt_pairs(adapter, receipts, canonical_json_bytes, hashlib.sha256)


def phase_input(adapter, receipts, prompt: str) -> list[dict[str, Any]]:
    return input_engine().receipt_phase_input(adapter, receipts, prompt, canonical_json_bytes, hashlib.sha256)

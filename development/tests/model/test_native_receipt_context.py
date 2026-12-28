"""Cross-engine evidence equivalence. All sources are local, synthetic fixtures."""

from types import SimpleNamespace
import json
import random

import pytest

from eva.adapters.model import receipt_context as selection
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_authored_artifact_context import _version, _working_note, _latest, _raw
from tests.model.test_preparation_efficiency import phase_input


@pytest.fixture(params=["python", "rust"])
def engine(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(selection, "_engine", None)
    elif selection._engine is None:
        pytest.skip("Build eva-dialogue-rs with CONTEXT_SELECTION_VERSION=1")


def _reference(index):
    return {"model_view_call_id": f"call-{index}", "model_view_reference": "/result/text"}


def test_literal_slices_match_on_unicode_escaped_boundaries_and_first_ties(monkeypatch):
    native = selection._engine
    if native is None:
        pytest.skip("Native receipt selector unavailable")
    rng = random.Random(558)
    escapes = "🚀λé" + '"\\' + "".join(chr(i) for i in range(1, 32))
    for index in range(40):
        text = "".join(rng.choices(escapes, k=720))
        escaped = json.dumps(text, ensure_ascii=False)[1:-1]
        left, right = [(text, escaped), (escaped, text), (text, text)][index % 3]
        literals = {
            "first": ("🚀" + left[:-9], _reference(1)),
            "second": ("λ" + left[:-9], _reference(2)),
        }
        value = "é" + right[1 + index :] + "🚀"
        monkeypatch.setattr(selection, "_engine", None)
        expected = selection.literal_view(value, literals)
        monkeypatch.setattr(selection, "_engine", native)
        actual = selection.literal_view(value, literals)
        assert canonical_json_bytes(expected) == canonical_json_bytes(actual)
        assert isinstance(actual, dict)
        (fragment,) = [part for part in actual["parts"] if isinstance(part, dict)]
        assert fragment["model_view_call_id"] == "call-1"


def test_repeated_seed_prefers_longest_exact_source_then_first_match(engine):
    seed = "λ" * 64
    genuine = seed * 10 + "🙂" * 64
    source = seed * 4 + "X" + genuine + "Y" + genuine
    rendered = selection.literal_view(genuine, {"anchor": (source, _reference(4))})
    assert isinstance(rendered, dict)
    (fragment,) = rendered["parts"]
    assert fragment["start"] == len(seed) * 4 + 1
    assert fragment["characters"] == len(genuine)
    assert selection.literal_view(genuine, {}) == genuine


def test_overlaps_are_exact_and_do_not_mix_filtered_reads(engine):
    # The first two already-selected pages cover page 3. Page 4 differs at
    # one Unicode character. Page 5 has a different query/filter scope.
    rows = [
        (1, "reader", True, [(0, 0, 3, "a🙂c")]),
        (2, "reader", True, [(0, 3, 5, "λe")]),
        (3, "reader", False, [(0, 1, 5, "🙂cλe")]),
        (4, "reader", False, [(0, 1, 5, "🙂cδe")]),
        (5, "reader", False, [(1, 1, 5, "🙂cλe")]),
    ]
    calls = []

    def measure(positions):
        calls.append(list(positions))
        return 12, [12, 1]

    assert selection.rank_working_reads(rows, {"reader": (b"op", 0)}, None, set(), measure) == [5]
    assert calls == [[5, 4]]


def test_checkpoint_uses_observed_versions_only_and_skips_oversize_page(engine):
    rows = [
        (1, "old", False, [(1, 0, 3, "old")]),
        (3, "fresh", False, [(2, 0, 3, "new")]),
        (4, "authored", False, [(3, 0, 3, "art")]),
        (6, "other", False, [(4, 0, 3, "yes")]),
        (7, "other", False, [(4, 3, 6, "too")]),
    ]
    origins = {
        "old": (b"version", 0),
        "fresh": (b"version", 2),
        "unread": (b"version", 5),
        "authored": (b"notes", 1),
        "other": (b"document", 5),
    }
    calls = []

    def measure(positions):
        calls.append(list(positions))
        return 9, [15, 5, 4, 2]

    restored = selection.rank_working_reads(rows, origins, 5, {1, 3, 4}, measure)
    assert restored == [6, 4]
    assert calls == [[7, 6, 4, 3]]


def test_tokenizer_failure_is_not_replayed(engine):
    calls = []

    def fail(positions):
        calls.append(list(positions))
        raise RuntimeError("vocabulary")

    with pytest.raises(RuntimeError, match="vocabulary"):
        selection.rank_working_reads(
            [(1, "r", False, [(1, 0, 1, "x")])], {"r": (b"a", 0)}, None, set(), fail
        )
    assert calls == [[1]]


def test_full_rendered_request_and_budget_selection_are_identical(monkeypatch):
    native = selection._engine
    if native is None:
        pytest.skip("Native receipt selector unavailable")
    source = _version("Synthetic")
    pages = tuple(source.page(f"page-{n}", offset=1500 * n, limit=5000) for n in range(4))
    history = (source.read, *pages, _working_note("checkpoint", 2, "Retain findings."), _latest())
    original = _raw(history)
    model = object.__new__(Model)
    monkeypatch.setattr(
        model, "_resource_budget", SimpleNamespace(max_input_tokens=65536), raising=False
    )

    def render(engine):
        monkeypatch.setattr(selection, "_engine", engine)
        chosen, _ = model._receipt_context_selection(history, defer_local_reads=True)
        retained = model._retain_working_reads(
            history, chosen[:-1], chosen[-1], prompt="", instructions="", tools=()
        )
        assert len(retained) > len(chosen) - 1
        return canonical_json_bytes(phase_input(Model, (*retained, chosen[-1])))

    assert render(None) == render(native)
    assert original == _raw(history)


def test_wrong_library_fails_before_context_selection(monkeypatch):
    monkeypatch.setattr(
        selection,
        "import_module",
        lambda _: SimpleNamespace(INTERFACE_VERSION=2, CONTEXT_SELECTION_VERSION=1),
    )
    with pytest.raises(ImportError, match="receipt selection"):
        selection._load()


def test_receipt_index_matches_nested_anchors_escapes_and_slices(monkeypatch):
    native = selection._engine
    if getattr(native, "RECEIPT_INDEX_VERSION", None) != 1:
        pytest.skip("Build eva-dialogue-rs with RECEIPT_INDEX_VERSION=1")
    text = 'observed "value" 🧠 / ~\n' * 90
    other = "another λ" * 140
    local = {"proof": {"model_view_reference": "/a~1b~0c/0"}, "a/b~c": [text], "copy": text}
    document = json.dumps([other, text, other], ensure_ascii=False)

    def render(engine):
        monkeypatch.setattr(selection, "_engine", engine)
        index = selection.literal_index()
        if engine is not None:
            assert isinstance(index, engine.ReceiptIndex)
        source = {"ref": {"model_view_reference": "/source"}, "a/b~c": [text], "other": other}
        # A reference disqualifies its parent, never its literal siblings.
        assert not index.retain(source, "", "first", "a" * 64, True)
        assert not index.retain(source, "", "second", "b" * 64, True)
        exact = index.compress(local)
        assert exact["a/b~c"] == [text]
        assert exact["copy"]["model_view_reference"] == "/a~1b~0c/0"
        assert exact["copy"]["model_view_call_id"] == "first"
        encoded = index.encoded_string_view({"content": document})
        assert len(encoded["content"]["parts"]) == 7
        sliced = index.literal_slice_view({"text": text[10:], "title": text[10:]})
        assert isinstance(sliced["text"], dict)
        assert sliced["title"] == text[10:]
        return canonical_json_bytes([exact, encoded, sliced])

    assert render(None) == render(native)


def test_request_key_released_without_waiting_for_cycle_collection(engine):
    import gc
    import weakref

    class Key(str):
        pass

    def render():
        call_id = Key("request-key")
        source = SimpleNamespace(
            call=SimpleNamespace(name="read", call_id=call_id),
            output={"status": "verified", "result": [{"text": "source" * 300}]},
            model_output=None,
        )
        from typing import cast
        from eva.application.conversation import ConversationActionReceipt
        Model._receipt_model_views((cast(ConversationActionReceipt, source), _latest()))
        return weakref.ref(call_id)

    enabled = gc.isenabled()
    gc.disable()
    try:
        assert render()() is None
    finally:
        if enabled:
            gc.enable()


def test_index_selection_rejects_unknown_binary_before_request(monkeypatch):
    library = SimpleNamespace(
        INTERFACE_VERSION=2,
        CONTEXT_SELECTION_VERSION=1,
        receipt_slice_candidates=lambda: None,
        rank_working_reads=lambda: None,
    )
    monkeypatch.setattr(selection, "import_module", lambda _: library)
    assert selection._load() is library  # A previous v2 binary still works.
    library.RECEIPT_INDEX_VERSION = 2
    with pytest.raises(ImportError, match="receipt index"):
        selection._load()

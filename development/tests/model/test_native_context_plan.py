"""Parity of the model-context plan with isolated, authorized fixture reads."""

from dataclasses import replace
from hashlib import sha256
import random

import pytest

from eva.application import task_runtime
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_authored_artifact_context import _latest, _raw, _version
from tests.model.test_catalogue_model_view import _coverage_pages, _working_note


@pytest.fixture
def native():
    return task_runtime.engine()


def test_native_plan_has_identical_wire_and_source_boundaries(native):
    page, *_ = _coverage_pages()
    source = _version("Synthetic")
    first = page("first", limit=1300)
    second = page("second", offset=1100, limit=1200)
    # This read is covered only by the two earlier pages together.
    combined = page("combined", offset=800, limit=1400)
    scoped = page("distinct-pointer", pointer="/call/arguments", limit=1200)
    old = _working_note("old", 1, "Saved findings.")
    new = _working_note("new", 2, "Additional findings.")
    authored = source.page("observed")
    duplicate = source.page("duplicate")
    histories = (
        (first, second, combined, scoped, _latest()),
        (old, first, second, new, combined, scoped, _latest()),
        (source.write, source.read, authored, duplicate, new, _latest()),
        (old, first, _working_note("lost-id", 3, "Changed.", ids=("another",)), _latest()),
    )

    # Selected positions, retained artifacts and exact overview bytes from
    # the previous source planner, first under pressure and then unrestricted.
    cases = (
        ((4,), "28aa9bda857763b25131e23f33f34623d815e3599d7a03e4f36d2731b3952e65"),
        ((0, 1, 3, 4), "e175b1a9c34033d62fe8119bd730667656ab857cf6f0deb443a20e92fc5138e8"),
        ((3, 6), "3df218bd72133cc34fde0fbee0086e7f8183ad6ff7121d9b4e07d8dd89e284e6"),
        ((3, 4, 5, 6), "7d04e9960dbd49fbfa290f572488bbe4cfd42fc4f1e16f450fc9435e04888219"),
        ((0, 1, 4, 5), "77921436402864f68b03e44aded363c6c037deaafc3aa1e8d4994501168fcf54"),
        ((0, 1, 3, 4, 5), "c66c2472e63d78a0c28c24da9a81b9dff5f6109062dcf1073f41d2a67b0d3c55"),
        ((0, 2, 3), "7a07fabd918f71e7c3ee38f23b0b5a14d643432853a3ae266eb198d5ec3d5b07"),
        ((0, 1, 2, 3), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
    )
    for i, rows in enumerate(histories):
        raw = _raw(rows)
        expected_pages = {"duplicate"} if i == 2 else set()
        assert task_runtime.engine().working_artifact_page_calls(rows) == expected_pages
        for pressure, (positions, digest) in zip((True, False), cases[2*i:2*i+2], strict=True):
            selected, note = Model._receipt_context_selection(
                rows, defer_local_reads=pressure, archive_discovery_reads=True,
            )
            assert _raw(selected) == _raw(tuple(rows[j] for j in positions))
            assert sha256(note.encode()).hexdigest() == digest
        assert _raw(rows) == raw


def test_plan_revision_and_checkpoint_gate_are_strict(native):
    page, *_ = _coverage_pages()
    read = page("read", limit=50)
    actions = ("save_work_progress", "use_connector_tool")
    verified = _working_note("first", 1, "Observed.")
    invalid = replace(verified, output={**verified.output, "task_completion_verified": 0})
    # 0 == False and True == 1 are not protocol equivalences.
    assert native.saved_work_progress(invalid) is None
    assert native.saved_work_progress(_working_note("bool", True, "Invalid.")) is None
    assert native.saved_work_progress(_working_note("duplicate", 2, "", ids=("x", "x"))) is None
    assert native.research_checkpoint_due((verified,) + (read,) * 4, actions)
    assert not native.research_checkpoint_due((verified,) + (read,) * 3, actions)
    assert not native.research_checkpoint_due((verified,) + (read,) * 4 + (_latest(),), actions)
    rng = random.Random(631)
    for _ in range(120):
        steps = [(rng.choice([1, 2, 3, False, 4, -1]),
                  rng.choice([("a",), ("b",), ("b", "a"), (), ("a", "a")]))
                 for _ in range(rng.randint(0, 7))]
        count = rng.randint(0, 6)
        rows = tuple(_working_note(str(i), revision, "Progress.", ids=ids)
                     for i, (revision, ids) in enumerate(steps)) + (read,) * count
        valid = {i: (rev, frozenset(ids)) for i, (rev, ids) in enumerate(steps)
                 if rev in (1, 2, 3, 4) and ids and len(ids) == len(set(ids))}
        assert task_runtime.engine().research_checkpoint_due(rows, actions) == bool(steps and count >= 4)
        for i, row in enumerate(rows):
            assert task_runtime.engine().saved_work_progress(row) == valid.get(i)
        snapshots, latest = task_runtime.engine().progress_snapshots(rows)
        if valid:
            end = max(valid)
            revision, keys = valid[end]
            if all(ver < revision and ids <= keys for i, (ver, ids) in valid.items() if i != end):
                assert latest == (end, revision)
                assert snapshots == {i: value[0] for i, value in valid.items()}
                continue
        assert (snapshots, latest) == ({}, None)


def test_native_index_does_not_merge_ingresses_or_filter_layouts(native):
    sources = [{"reader_tool_id": "read", "source_ingress_sha256": str(i) * 64,
                "source_version": "f" * 64} for i in range(2)]
    reads = [
        {"call_id": str(i), "source_index": i % 2, "selections": [
            {"pointer": "/λ/~0~1", "offset": i, "query": None, "limit": 1},
            {"json_filter": {"field": "/name", "equals": "é"}, "pointer": f"/{i % 5}"},
        ], "ranges": [{"pointer": "/λ/~0~1", "offset": i, "next_offset": i + 1, "selection_length": 600}]}
        for i in range(32)]
    digests = (
        "eb39c1221d87593db7e27edd8666a49526f664fb0eeb29fb45cb260896ee7268",
        "f1df85053c47ef531830ff4d2f08f3324f88c80e9fb3a68032d663cb2a9c9663",
        "d468d4046f66fbfd27300cb8880864775f03531f157d50fb142f791992b5d4cd",
    )
    for sample, digest in zip(([], reads[:1], reads), digests, strict=True):
        index = Model._deferred_read_index(sources, sample)
        assert sha256(canonical_json_bytes(index)).hexdigest() == digest


def test_adapter_failure_is_not_replayed(native, monkeypatch):
    page, *_ = _coverage_pages()
    rows = (page("one", limit=100), _latest())
    calls = []

    def interrupted(receipt, *, ancestor):
        calls.append((receipt.call.call_id, ancestor))
        raise RuntimeError("interrupted presentation")

    monkeypatch.setattr(Model, "_receipt_presentation", staticmethod(interrupted))
    with pytest.raises(RuntimeError, match="interrupted presentation"):
        native.context_selection_rows(Model, rows, set(), True, False)
    assert calls == [("one", True)]


def test_long_archived_job_can_reach_its_first_checkpoint():
    native = task_runtime.engine()
    actions = ("save_work_progress", "use_connector_tool")
    source = _version("Synthetic")
    reads = tuple(source.page(f"page-{n}", offset=200*n, limit=100) for n in range(6))
    assert native.research_checkpoint_due(reads, actions, archived_job=True)
    assert not native.research_checkpoint_due(reads[:-1], actions, archived_job=True)
    assert not native.research_checkpoint_due(reads, actions)
    assert not native.research_checkpoint_due(reads, ("use_connector_tool",), archived_job=True)
    assert not native.research_checkpoint_due((*reads, _latest()), actions, archived_job=True)

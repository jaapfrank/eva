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

    # Selected positions, retained artifacts and exact scoped overview bytes,
    # with the original source boundaries, first under pressure and then unrestricted.
    cases = (
        ((4,), "805d18ddd1422f67cb26206a3fe03b4e1207ef442346464b035e06ab00e535fa"),
        ((0, 1, 3, 4), "e175b1a9c34033d62fe8119bd730667656ab857cf6f0deb443a20e92fc5138e8"),
        ((3, 6), "2ec5f84a7a754e539d91785746bb51f3071970274e7b5e9b71e02056be0f9c09"),
        ((3, 4, 5, 6), "554049d22e2fa11dcf216b3d82cea734ece74322179dd0991898587ccf3fea23"),
        ((0, 1, 4, 5), "edcf87687267b0ec9d7e924d172442695345a5f9731fbf1cbf6056af5aac9431"),
        ((0, 1, 3, 4, 5), "4d31c42065329bac85be69ffa12699988425158b215fdb5c3c04b7b5921a6ed1"),
        ((0, 2, 3), "6d499026fc5a31de9733aa5946621edcd08de1a5eec0cb03f6f80c744e030d4f"),
        ((0, 1, 2, 3), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
    )
    # Hash the original serialized index separately from the shorter navigation text.
    indexes = (
        "7f587eddcec44a603c66e29a5b7d4dbc18ad1bbdda3005c88f963da9926a713c",
        "7f8daebb2188b55fdf8623e2c868ed2936bd3023001a128bfb25951bd73e13ce",
        "69dc35619ec59c0ecd8a0b44aeb57558f77c0efceb4137b68bb5bf0b40f24cf8",
        "828b84740afeb7428c9d7d95405c5ef6b54b7bf8faff1f119d9d0e0f74455b9c",
        "922cf4e9b520e5030d9a3c5a1f297833b7e6c8f9d020066d2a1be087b823e479",
        "450a7a73fcbb1f88a7e979fa7dbe9dd8cb6d423d062f50fffcd4fbca4f0d28c9",
        "39ce5e12740a5ecbade7bb819a9ee64765977437127eb8314768b2f58c6d37e4",
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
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
            index = note.partition("\n")[2]
            assert sha256(index.encode()).hexdigest() == indexes[2*i + int(not pressure)]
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
    reads = tuple(source.page(f"page-{n}", offset=200 * n, limit=100) for n in range(4))
    assert native.research_checkpoint_due(reads, actions, archived_job=True)
    assert not native.research_checkpoint_due(reads[:-1], actions, archived_job=True)
    assert not native.research_checkpoint_due(reads, actions)
    assert not native.research_checkpoint_due(reads, ("use_connector_tool",), archived_job=True)
    assert not native.research_checkpoint_due((*reads, _latest()), actions, archived_job=True)

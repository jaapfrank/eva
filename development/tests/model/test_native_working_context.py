"""Model-input restoration under pressure, with isolated retained sources."""

from types import SimpleNamespace

import pytest

from eva.application import task_runtime
from eva.adapters.model.contracts import ConversationModelError, ConversationModelInputBudgetExceeded
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from tests.model.test_authored_artifact_context import _latest, _raw, _version, _working_note


@pytest.fixture
def engine():
    return task_runtime.engine()


@pytest.fixture
def rows():
    source = _version("Synthetic")
    pages = tuple(source.page(f"page-{n}", offset=2000 * n, limit=1100) for n in range(4))
    duplicate = source.page("duplicate", offset=2000, limit=1100)
    saved = _working_note("checkpoint", 2, "Use verified earlier evidence.")
    return (source.read, *pages, duplicate, saved, _latest())


def _restore(model, history, prior):
    return model._retain_working_reads(
        history, prior, history[-1], prompt="Question", instructions="Use retained evidence.", tools=()
    )


def test_order_and_budget_match_across_tight_and_roomy_envelopes(engine, rows, monkeypatch):
    model = object.__new__(Model)
    original = _raw(rows)
    # The shared selection schema now leaves space for one more original page.
    medium = (0, 2, 3, 4, 6)
    roomy = (0, 1, 2, 3, 4, 6)
    for indices, retained in (
        ((0, 6), ((0, 6), (0, 4, 6), medium, roomy, roomy)),
        ((0, 2, 6), ((0, 2, 6), (0, 2, 6), medium, roomy, roomy)),
    ):
        prior = tuple(rows[i] for i in indices)
        for maximum, positions in zip((512, 2048, 3200, 5500, 32768), retained, strict=True):
            monkeypatch.setattr(model, "_resource_budget", SimpleNamespace(max_input_tokens=maximum), raising=False)
            actual = _restore(model, rows, prior)
            assert all(receipt is rows[i] for receipt, i in zip(actual, positions, strict=True))
            assert rows[-3] not in actual
    assert _raw(rows) == original


def test_only_input_capacity_rejections_can_remove_an_estimated_page(engine, rows, monkeypatch):
    model = object.__new__(Model)
    monkeypatch.setattr(model, "_resource_budget", SimpleNamespace(max_input_tokens=65536), raising=False)
    prior = (rows[0], rows[-2])
    attempts = []

    def reject_one(body, *, autonomous):
        assert not autonomous
        attempts.append(tuple(item["call_id"] for item in body["input"] if item["type"] == "function_call"))
        if len(attempts) == 1:
            raise ConversationModelInputBudgetExceeded("whole envelope does not fit")

    monkeypatch.setattr(model, "_admit_request", reject_one)
    admitted = _restore(model, rows, prior)
    assert len(attempts) == 2
    assert set(attempts[0]) - set(attempts[1]) == {"page-0"}
    assert tuple(item.call.call_id for item in admitted) == attempts[1][:-1]
    attempts.clear()

    def denied(body, *, autonomous):
        attempts.append(body)
        raise ConversationModelError("no permission")

    monkeypatch.setattr(model, "_admit_request", denied)
    with pytest.raises(ConversationModelError, match="no permission"):
        _restore(model, rows, prior)
    assert len(attempts) == 1


def test_changed_latest_output_keeps_original_prior_actions(engine, rows, monkeypatch):
    model = object.__new__(Model)
    monkeypatch.setattr(model, "_resource_budget", SimpleNamespace(max_input_tokens=65536), raising=False)
    prior = (rows[0], rows[-2])
    original = model._phase_admission_body

    def changed(**kwargs):
        body = original(**kwargs)
        if kwargs["prior_actions"] != prior:
            body["input"][-1]["output"] = "different"
        return body

    monkeypatch.setattr(model, "_phase_admission_body", changed)
    monkeypatch.setattr(model, "_admit_request", lambda *a, **k: pytest.fail("unbound latest result"))
    assert _restore(model, rows, prior) is prior


def test_failed_estimate_is_not_replayed(engine, rows, monkeypatch):
    model = object.__new__(Model)
    monkeypatch.setattr(model, "_resource_budget", SimpleNamespace(max_input_tokens=65536), raising=False)
    count = []

    def broken(*args):
        count.append(1)
        raise RuntimeError("unavailable vocabulary")

    monkeypatch.setattr("eva.adapters.model.pydantic_conversation.ordinary_length", broken)
    with pytest.raises(RuntimeError, match="unavailable vocabulary"):
        _restore(model, rows, (rows[0], rows[-2]))
    assert count == [1]


def test_scoped_archive_does_not_refill_the_window_after_progress(rows):
    from eva.adapters.model.pydantic_conversation import _input_tokenizer, ordinary_length
    from eva.contracts.canonical_json import canonical_json_bytes
    model = object.__new__(Model)
    model._resource_budget = SimpleNamespace(max_input_tokens=65536)
    original = _raw(rows)
    prior = (rows[0], rows[-2])
    full = _restore(model, rows, prior)
    compact = model._retain_working_reads(
        rows, prior, rows[-1], prompt="Question", instructions="Use retained evidence.",
        tools=(), compact_history=True)
    assert compact == (rows[0], rows[4], rows[-2])
    assert _raw(rows) == original

    def tokens(actions):
        body = model._phase_admission_body(
            prompt="Question", instructions="Use retained evidence.", tools=(),
            prior_actions=actions, completed_action=rows[-1])
        return ordinary_length(_input_tokenizer(), canonical_json_bytes(body).decode())

    base = tokens(prior)
    assert tokens(compact) - base < (tokens(full) - base) / 2


def test_scoped_archive_preserves_authored_pages_and_current_phase():
    model = object.__new__(Model)
    model._resource_budget = SimpleNamespace(max_input_tokens=65536)
    source = _version("Synthetic")
    pages = tuple(source.page(f"page-{n}", offset=2000 * n, limit=1100) for n in range(4))
    saved = _working_note("checkpoint", 2, "Use verified earlier evidence.")
    history = (source.write, source.read, *pages[:2], saved, *pages[2:], _latest())
    prior = (source.write, source.read, saved)
    restored = model._retain_working_reads(
        history, prior, history[-1], prompt="Question", instructions="Use retained evidence.",
        tools=(), compact_history=True)
    assert restored == history[:-1]

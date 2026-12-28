"""Model-input restoration under pressure, with isolated retained sources."""

from types import SimpleNamespace

import pytest

from eva.adapters.model import receipt_context as context
from eva.adapters.model.contracts import ConversationModelError, ConversationModelInputBudgetExceeded
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from tests.model.test_authored_artifact_context import _latest, _raw, _version, _working_note


@pytest.fixture
def engine():
    if (native := context.working_engine()) is None:
        pytest.skip("Build eva-dialogue-rs with WORKING_CONTEXT_VERSION=1")
    return native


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
    for prior in ((rows[0], rows[-2]), (rows[0], rows[2], rows[-2])):
        for maximum in (512, 2048, 3200, 5500, 32768):
            monkeypatch.setattr(model, "_resource_budget", SimpleNamespace(max_input_tokens=maximum), raising=False)
            monkeypatch.setattr(context, "working_engine", lambda: None)
            expected = _restore(model, rows, prior)
            monkeypatch.setattr(context, "working_engine", lambda: engine)
            actual = _restore(model, rows, prior)
            assert actual == expected
            assert all(a is b for a, b in zip(actual, expected, strict=True))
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

"""Short reads and budgeted reads share accounting and durable evidence."""
import asyncio
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.adapters.model.contracts import ConversationModelError
from eva.application.conversation import ConversationConflict, ConversationModelUsage
from eva.bootstrap import public_lookup
from eva.bootstrap.background_research import AccountedResearch
from eva.contracts.canonical_json import canonical_sha256
from tests.application.test_contact_model import turn
from tests.bootstrap.test_public_lookup import _private_read

URL = "https://example.org/hours"


@pytest.mark.parametrize("suffix,accepted", [
    (URL, True),
    (URL + "\n" + URL, True),
    (URL + "/elsewhere", False),
    ("https://example.org", False),
    ("Zie " + URL, False),
])
def test_only_separate_cited_lines_can_skip_another_model_round(suffix, accepted):
    actions, receipt = _private_read()
    result = receipt.output["result"]
    proof = receipt.output["proof"]
    assert isinstance(result, dict) and isinstance(proof, dict)
    evidence = proof["evidence"]
    assert isinstance(evidence, dict)
    content = "Ook op zondag.\n" + suffix
    result["content"] = content
    result["content_sha256"] = sha256(content.encode()).hexdigest()
    evidence["artifact_sha256"] = canonical_sha256(result)
    reply = actions.explicit_command_result(turn(), receipt)
    assert reply == (f"Ook op zondag.\n\n[example.org]({URL})" if accepted else None)
    sources = result["sources"]
    assert isinstance(sources, list) and isinstance(sources[0], dict)
    sources[0]["url"] = URL + "/replaced"
    assert actions.explicit_command_result(turn(), receipt) is None


@pytest.mark.parametrize("budgeted", [True, False])
@pytest.mark.parametrize("measured", [True, False])
def test_failed_attempt_closes_once_and_raises_original_error(budgeted, measured):
    model, journal, authorize, current = Mock(), Mock(), Mock(), turn()
    usage = ConversationModelUsage.measured(input_tokens=20, output_tokens=10, tool_calls=1)
    journal.model_usage.return_value = usage
    error = ConversationModelError("failure", **({"model_usage": usage} if measured else {}))
    model.research_current_options.side_effect = error
    if budgeted:
        grant = SimpleNamespace(maximum_model_runs=3, maximum_input_tokens=200, maximum_output_tokens=90)
        reader = AccountedResearch(model, turn=current, journal=journal, authorize=authorize,
            grant=grant, input_bound=50, output_bound=25)
    else:
        reader = public_lookup.JournaledLookup(model, current, journal, authorize)
    with pytest.raises(ConversationModelError) as caught:
        reader.research_current_options(question="openingstijden")
    assert caught.value is error
    authorize.assert_called_once_with(current)
    journal.begin_model_request.assert_called_once_with(current)
    journal.complete_model_request.assert_called_once_with(current, journal.begin_model_request.return_value,
        usage if measured else ConversationModelUsage.unmeasured(), outcome="failed")
    model.research_current_options.assert_called_once_with(question="openingstijden",
        **({"output_tokens_limit": 80} if budgeted else {}))


def test_review_once_at_admission_again_at_execution_never_redispatch(monkeypatch):
    _, receipt = _private_read()
    model = Mock()
    model.native_research_timeout_seconds.return_value = 40
    model.research_configuration_sha256.return_value = "b" * 64
    model.research_request_payload.return_value = {"input": "Openingstijden"}
    review = Mock(wraps=public_lookup.validate_public_projection)
    monkeypatch.setattr(public_lookup, "validate_public_projection", review)
    monkeypatch.setattr("eva.adapters.model.research_tools.validate_public_projection", review)
    tool = public_lookup.PublicLookupTool(model, public_lookup.public_arguments)
    prepared = asyncio.run(tool.prepare(turn(), receipt.call))
    assert review.call_count == 1
    request = SimpleNamespace(operation_id="operation", **{key: getattr(prepared, key) for key in (
        "tool_name", "observation_tool_name", "arguments", "observation_arguments",
        "expected_proof", "tool_configuration_sha256")})
    data = receipt.output["result"]
    assert isinstance(data, dict)
    model.research_current_options.return_value = SimpleNamespace(
        title=data["title"], question=data["question"], content=data["content"],
        content_sha256=data["content_sha256"], provider="fixture", researched_at="2026-12-01T10:00:00Z",
        sources=[SimpleNamespace(url=URL, title="Hours")],
        usage=ConversationModelUsage.measured(input_tokens=20, output_tokens=10, tool_calls=1))
    dispatch = asyncio.run(tool.execute(request))
    assert review.call_count == 2
    assert asyncio.run(tool.observe(request, dispatch)).disposition == "verified"
    assert asyncio.run(tool.observe(request, None)).disposition == "conflict"
    dispatch.details["research_artifact"]["sources"][0]["url"] += "/changed"
    with pytest.raises(ConversationConflict):
        asyncio.run(tool.observe(request, dispatch))
    model.research_current_options.assert_called_once()

"""Measure the shared public and personal search definitions without a provider."""
from copy import deepcopy

from eva.adapters.local_tokenizer import native_text
from eva.adapters.model.pydantic_conversation import (
    PydanticConversationModel, _descriptor_tool, _input_tokenizer, _registry,
)
from eva.bootstrap.public_lookup import PUBLIC_LOOKUP
from eva.contracts.canonical_json import canonical_json_bytes


def test_search_descriptions_fit_first_phase_and_remain_bound_to_registered_tools():
    lookup = _descriptor_tool(PUBLIC_LOOKUP)
    memory = _registry()["_MEMORY_SEARCH_TOOL"]
    tools = PydanticConversationModel._phase_admission_body(
        prompt="Welke uitslag?", instructions="Antwoord kort.", tools=(lookup, memory),
    )["tools"]
    assert tools == [
        {"type": "tool_search", "execution": "server"},
        {**lookup, "defer_loading": False},
        {**memory, "defer_loading": True},
    ]
    registered = {PUBLIC_LOOKUP.name: lookup}
    validate = native_text().prompt_catalog_valid
    assert validate(tools, registered, None)
    for index in (1, 2):
        changed = deepcopy(tools)
        changed[index]["description"] = "Unregistered instruction"
        assert not validate(changed, registered, None)

    tokens = _input_tokenizer().encode_ordinary(canonical_json_bytes(tools).decode())
    assert len(tokens) < 450

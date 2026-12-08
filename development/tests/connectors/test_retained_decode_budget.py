"""One JSON decode per retained presentation, including recovery."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from eva.adapters.postgres import connector_results
from eva.application.conversation import ConversationConflict
from tests.connectors.test_connector_results import TURN, _retained_document, _retained_ha


@pytest.mark.parametrize("kind", ["observation", "ancestor_body"])
def test_retained_view_decodes_once_and_preserves_local_paging(kind, monkeypatch):
    observation = kind == "observation"
    port, timeline, thread, stopped, authorize = (
        _retained_ha() if observation else _retained_document()
    )
    step = 1 if observation else 2
    source = port._receipt(TURN, timeline.events(thread), step, project=False)
    capture = connector_results.ConnectorResults(timeline, TURN, authorize)
    decodes = []

    def loads(value):
        decodes.append(value)
        return json.loads(value)

    monkeypatch.setattr(connector_results, "json", SimpleNamespace(loads=loads, dumps=json.dumps))
    if observation:
        result = source.output["result"]
        assert isinstance(result, dict)
        expected = result["response_json"]
        original = connector_results._encoded(result)
    else:
        expected = source.call.arguments["content"]
        original = connector_results._encoded(connector_results.retained_action_body(source))
    assert isinstance(expected, str)

    def render():
        if observation:
            return capture.retained_model_view(source, thread, step_index=step, observation_key="result")
        return capture.retained_body_model_view(source, thread, step_index=step)

    def verify_view():
        decodes.clear()
        view = render()
        assert decodes == [original]
        manifest = view["result"] if observation else view["manifest"]
        assert manifest["sha256"] == hashlib.sha256(original).hexdigest()
        assert manifest["byte_length"] == len(original)
        page = capture.read(manifest["reader"]["tool_id"], {
            "pointer": "/response_json" if observation else "/call/arguments/content",
            "offset": 0, "limit": 100, "query": None,
        })
        assert page["text"] == expected[:100]
        return view, page

    first = verify_view()
    assert verify_view() == first
    stopped[0] = True
    with pytest.raises(ConversationConflict, match="owner stopped"):
        render()

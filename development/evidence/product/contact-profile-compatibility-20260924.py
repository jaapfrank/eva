"""Compare six serialized requests with a fixed, installed provider and no network."""
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from eva.adapters.model import openai_codex_provider as provider
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from contact_comparison_fixtures import cases_for_comparison


class OfflineCapture(BaseException):
    """Stop at the transport before the SDK can retry."""


def capture_requests():
    bodies = []

    async def offline_transport(self, request):
        if request.url.path.endswith("/responses/input_tokens"):
            raise RuntimeError("Unexpected token-count request")
        bodies.append(json.loads(await request.aread()))
        raise OfflineCapture()

    tools = PostgresDelegatedWorkActions.conversation_tools()
    with (
        patch.object(provider._CodexTransport, "handle_async_request", offline_transport),
        patch.object(PydanticConversationModel, "_load_auth", return_value=("fixture", "fixture")),
        patch("socket.socket.connect", side_effect=RuntimeError("Offline only")),
        patch("socket.socket.connect_ex", side_effect=RuntimeError("Offline only")),
    ):
        for name, models, args, kwargs in cases_for_comparison():
            kwargs["available_actions"] = () if name == "accepted_work" else tuple(t.name for t in tools)
            for model_name in models:
                model = PydanticConversationModel(
                    auth_file=Path("unused"), model=model_name, reasoning_effort="low",
                    timeout_seconds=35, conversation_tools=tools,
                )
                try:
                    model.generate(*args, **kwargs)
                except OfflineCapture:
                    continue
                raise RuntimeError("Request did not reach the offline transport")
    return bodies


rows = []
bodies = capture_requests()
assert len(bodies) == 6
for index, name in enumerate(("greeting", "small_talk_during_work", "accepted_work")):
    pair = bodies[index * 2:index * 2 + 2]
    normalized = [{k: v for k, v in body.items() if k != "model"} for body in pair]
    differences = sorted(k for k in set(normalized[0]) | set(normalized[1])
                         if normalized[0].get(k) != normalized[1].get(k))
    rows.append({"case": name, "models": [body["model"] for body in pair],
                 "body_difference_keys_except_model": differences,
                 "different_body_fields": {k: [normalized[0].get(k), normalized[1].get(k)] for k in differences},
                 "tools_equal": pair[0].get("tools") == pair[1].get("tools"),
                 "reasoning_equal": pair[0].get("reasoning") == pair[1].get("reasoning"),
                 "reasoning": pair[0].get("reasoning"),
                 "tool_types": [tool["type"] for tool in pair[0].get("tools", [])],
                 "tool_names": [tool.get("name", tool["type"]) for tool in pair[0].get("tools", [])],
                 "deferred_function_count": sum(bool(tool.get("defer_loading")) for tool in pair[0].get("tools", []))})
    assert pair[0].get("tools") == pair[1].get("tools"), name
    assert pair[0].get("reasoning") == pair[1].get("reasoning"), name
    assert set(differences).issubset({"include"}), (name, differences)
result = {"actual_provider_requests": 0, "network_transport_disabled": True,
          "provider_source_sha256": hashlib.sha256(Path(provider.__file__).read_bytes()).hexdigest(),
          "scope": "Installed provider and dependencies, synthetic credentials; no runtime installation or live action. Shared synthetic identity, memory tool and all delegated-work descriptors. No latency claim for corrected route.",
          "rows": rows}
print("OFFLINE_RESULT="+json.dumps(result, ensure_ascii=False))

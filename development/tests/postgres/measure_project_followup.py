"""Opt-in subscription measurement. Only synthetic turns and a disposable database.

Run explicitly with pytest -s and EVA_PROJECT_PROBE_AUTH set to an existing
subscription lease. No real channel, household file, or provider fallback.
"""
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from io import StringIO
import json
from math import ceil
import os
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import pytest

from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from tests.postgres.test_project_followup import (
    _ack, _feedback, _tick,
    idle_lane as idle_lane, isolated_settings as isolated_settings, opening as opening,
    project as project, scope as scope,
)
from tests.postgres.test_heartbeat_followup import NOW
from tests.postgres.test_runtime_resource_usage import _budget


@pytest.mark.skipif(not os.getenv("EVA_PROJECT_PROBE_AUTH"), reason="explicit subscription lease required")
def test_project_proposal_and_return(project, tmp_path):
    state = project
    auth = Path(os.environ["EVA_PROJECT_PROBE_AUTH"])
    assert auth.is_absolute() and auth.is_file()
    decisions = []

    def decide(event, identity, memory, *args, **kwargs):
        assert len(decisions) < 3
        context = kwargs["private_day_context"]
        assert context["is_execution_permission"] is False and "PRIVATE_OTHER" not in str(context)
        assert context["family_moment"]["prepare"]
        assert any("3 panelen met elk 4 latjes" in row["text"] for row in context["sources"])
        settings = {"HOME": str(tmp_path), "EVA_DATA_DIR": str(tmp_path),
                    "EVA_MODEL_PROVIDER_DIRECTORY": str(tmp_path), "EVA_TIMEZONE": "Europe/Amsterdam"}
        with patch.dict(os.environ, settings, clear=True):
            model = PydanticConversationModel(auth_file=auth, model="gpt-6.3-astra",
                reasoning_effort="medium", resource_budget=_budget(), conversation_tools=())
            start = perf_counter()
            try:
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    choice = model.evaluate_sensory_event(event, identity, memory, *args, **kwargs)
            except Exception as error:
                pytest.fail(type(error).__name__, pytrace=False)
            elapsed = round(1000 * (perf_counter() - start))
        usage = choice.usage
        decisions.append(choice)
        assert usage is not None
        print(json.dumps({"decision": choice.disposition, "ms": elapsed, "input": usage.input_tokens,
            "output": usage.output_tokens, "requests": usage.model_attempts, "tools": usage.tool_calls,
            "return": choice.next_attention.at.isoformat() if choice.next_attention else None,
            "proposal": choice.expression}, ensure_ascii=False))
        return choice

    state.model.evaluate_sensory_event.side_effect = decide
    assert _tick(state, 0) == "respond"
    original = _ack(state, 201)
    topic = state.topic
    assert "latje" in original.lower() and "12" in original and "3" in original and "4" in original
    _feedback(state, 1, 201, original, "Liever later")
    assert _tick(state, 25) == "silence"
    assert state.store.claim_next_expression(now=state.now) is None
    revisit = decisions[-1].next_attention
    assert revisit and revisit.at > state.now and revisit.at < NOW + timedelta(hours=4)
    # The existing household heartbeat evaluates once per minute.
    due = ceil((revisit.at - NOW).total_seconds() / 60)
    if due > 26:
        assert _tick(state, due - 1) == "idle"
    assert _tick(state, due) == "respond"
    assert state.model.evaluate_sensory_event.call_args.args[0].payload["exchange_revisit"] is True
    followup = _ack(state, 205)
    assert state.topic == topic and "?" in followup and "12" not in followup
    assert followup != original and ("brug" in followup.lower() or "latje" in followup.lower())
    _feedback(state, 4, 205, followup, "Al geregeld")
    assert state.store.family_responses(state.old.principal_id, "telegram:101", (state.topic,),
        now=state.now + timedelta(minutes=1))[state.topic][1] == "dismiss"
    state.board.write_text(json.dumps({"contract": "EvaFamilyBoard/v1", "focus_items": [
        dict(state.focus, done=True)]}))
    # Include the following day's open window, even for a very late return.
    for minute in (due + 30, due + 60, 24 * 60):
        assert _tick(state, minute) == "idle"
        assert state.store.claim_next_expression(now=state.now) is None
    assert state.model.evaluate_sensory_event.call_count == len(decisions) == 3
    state.memory.recall_for_presence.assert_not_called()

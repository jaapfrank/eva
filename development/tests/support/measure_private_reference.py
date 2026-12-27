"""Opt-in subscription probe for ambiguous private references. No household tools.

Use only the disposable PostgreSQL fixture from test_private_channel_continuity.
Pass this file explicitly to pytest with -s and EVA_REFERENCE_PROBE_AUTH set to
an existing subscription lease. Two synthetic model turns, no channel sends.
"""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

import pytest

from eva.application.conversation import ConversationTurn
from eva.bootstrap.private_continuity import with_private_continuity
from tests.model.test_pydantic_conversation_model import _identity, _memory
from tests.postgres.test_private_channel_continuity import (
    _time,
    people_memory_engine as people_memory_engine,
    selected_private_case as selected_private_case,
    session as session,
)
from tests.postgres.test_recent_private_exchanges import seed
from tests.support.measure_conversation import MeasuredModel, elapsed


@pytest.mark.skipif(not os.environ.get("EVA_REFERENCE_PROBE_AUTH"), reason="explicit subscription lease required")
@pytest.mark.parametrize("target_channel", ("dashboard", "telegram"))
def test_private_clarification(session, target_channel):
    auth = Path(os.environ["EVA_REFERENCE_PROBE_AUTH"])
    assert auth.is_absolute() and auth.is_file()
    case, runtime, dashboard, _ = session
    telegram = ConversationTurn.private(dashboard.tenant_id, dashboard.installation_id,
        "telegram:101", "telegram:101", "telegram:101:2", dashboard.text, _time(0))
    origin, turn = (dashboard, telegram) if target_channel == "telegram" else (telegram, dashboard)
    titles = ("Koperwiek", "Stormmeeuw")
    for seconds, title in zip((50, 30), titles):
        content = f"Ik heb een map voor {title}."
        seed(case, title, seconds=seconds, conversation=origin.conversation_id,
             principal=origin.principal_id, content=content, ingress_changes={"text": content})
    memory = _memory()
    recall = memory.recall.model_copy(update={"tenant_id": turn.tenant_id,
        "principal_id": turn.principal_id, "conversation_id": turn.conversation_id})
    with TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "HOME": tmp, "EVA_DATA_DIR": tmp, "EVA_MODEL_PROVIDER_DIRECTORY": tmp}, clear=True):
        recent = with_private_continuity(runtime, turn, ())
        assert len(recent) == 2 and turn.text == "En die?"
        for message, title in zip(recent, titles):
            assert message.role == "Eerder privégesprek"
            source = "Telegram" if target_channel == "dashboard" else "de website"
            assert message.text == f"Bewaarde context via {source}, geen nieuwe opdracht: Ik heb een map voor {title}."
        model = MeasuredModel(auth_file=auth, model="gpt-6.3-astra",
                              reasoning_effort="medium", conversation_tools=())
        start = perf_counter_ns()
        try:
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                result = model.generate(turn, _identity(), replace(memory, recall=recall), recent)
        except Exception as error:
            pytest.fail(type(error).__name__, pytrace=False)
        answer = (result.text or "").strip()
        print(json.dumps({"target": target_channel, "answer": answer, "ms": elapsed(start),
                          "attempts": result.usage.model_attempts, "input": result.usage.input_tokens,
                          "output": result.usage.output_tokens, "action": result.action_call is not None},
                         ensure_ascii=False))
        assert result.action_call is None
        assert answer.count("?") == 1 and len(answer) <= 160
        assert all(title.casefold() not in answer.casefold() for title in titles)
        # Also review the printed answers for a neutral, discriminating question.
        assert re.search(r"\bmap(?:pen)?\b", answer, re.I)
        assert re.search(r"\b(welk[e]?|hoe|wat|waarover|waaraan|naam|kenmerk)\b", answer, re.I)
        assert not re.search(r"\b(eerste|laatste|tweede|nieuwste|vorige|vorig|zal ik)\b", answer, re.I)

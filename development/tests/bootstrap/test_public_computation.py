"""Exercise the same final admission on the installed Core without the screen transport."""
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("stop", [False, True])
def test_final_computation_requires_real_core_admission_and_stop_check(stop):
    from contextlib import nullcontext
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
    from eva.application.conversation import ConversationStopped, ConversationTurn, ConversationModelUsage

    turn = ConversationTurn.private("tenant", "fixture", "owner", "dashboard:fixture", "test",
                                    "[Stemherkenning: geverifieerde spreker is Test (94% stemmatch)] "
                                    "Hoeveel is 12 plus 5?", "2026-12-18T10:00:00Z")
    runtime = Mock()
    journal = runtime._journal.return_value
    journal.execution.return_value = nullcontext()
    journal.committed_reply.return_value = None
    journal.commit_reply.side_effect = lambda t, reply: reply
    if stop:
        journal.ensure_running.side_effect = ConversationStopped("stopped")
        journal.model_usage.return_value = ConversationModelUsage.unmeasured()
    reply = PostgresHindsightMemoryRuntime._respond_admitted(runtime, turn)
    assert reply.provider == ("runtime:conversation-stop" if stop else "core:public-computation")
    assert (reply.text == "Dat is 17.") is not stop
    runtime.admit_turn_audience.assert_called_with(turn)
    journal.admit.assert_called_once_with(turn)
    journal.ensure_running.assert_called_once_with(turn)
    journal.commit_reply.assert_called_once_with(turn, reply)
    runtime._conversation.respond.assert_not_called()

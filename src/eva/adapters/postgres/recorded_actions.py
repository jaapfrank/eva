"""Indexed private task receipts. Each adapter validates its own journal before replay."""

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline

from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationConflict


def action_record(call, output):
    return {"call_id": call.call_id, "name": call.name, "arguments": call.arguments, "output": output}


class RecordedStepActions:
    supports_indexed_steps = True
    authorize: Callable
    if TYPE_CHECKING:
        timeline: PostgresOperationalTimeline

        def _thread(self, index, /) -> str: ...
        def _recorded_data(self, events) -> dict: ...

    def active_context(self, turn):
        self.authorize(turn)
        return ()

    def pending(self, turn, *, step_index=0):
        self.authorize(turn)
        events = self.timeline.events(self._thread(step_index))
        if not events:
            return None
        data = self._recorded_data(events)
        call = ConversationActionCall(data["call_id"], data["name"], data["arguments"])
        return ConversationActionReceipt(call, data["output"])

    def _replay(self, turn, call, step_index, conflict):
        saved = self.pending(turn, step_index=step_index)
        if saved is not None and saved.call != call:
            raise ConversationConflict(conflict)
        return saved

"""Temporary speaker identity confirmed through the existing private Telegram route."""

import hashlib
import secrets
import sqlalchemy as sa
from eva.adapters.postgres.operational_timeline import (
    PostgresOperationalTimeline,
    operational_events,
    CheckpointConflict,
)
from eva.application.conversation import GroundedReply
from eva.application.task_runtime import engine


class VoiceIdentity:
    def __init__(self, server, runtime, delivery, recipient):
        self.server, self.runtime, self.delivery, self.recipient = (
            server,
            runtime,
            delivery,
            recipient,
        )
        self.timeline = PostgresOperationalTimeline(
            server.store._engine, server.store.scope
        )
        self.owner = str(server.authority.policy.owner_principal_id)
        self.owner_binding = server.authority.policy.principal_binding_id

    def now(self):
        return self.server.authority.clock().replace(microsecond=0)

    def thread(self, session_id):
        from uuid import UUID

        return "voice-identity:" + str(UUID(session_id))

    def data(self, session_id):
        events = self.timeline.events(self.thread(session_id))
        return None if not events else events[0].payload["data"]

    def current(self, data):
        binding = data["session"]
        actual = self.server.sessions.read(
            binding["session_id"], binding["satellite_id"], binding["device_id"]
        )
        return engine().household_speaker_current(self, data, actual)

    def request(self, session_binding):
        session_id = session_binding["session_id"]
        thread = self.thread(session_id)
        existing = self.data(session_id)
        if existing is not None:
            self.current(existing)
            state = self.timeline.load(thread)
            return {
                "status": engine().household_speaker_status(state, self.now()),
                "new_message_sent": False,
            }
        chat_id = self.recipient()
        code = secrets.token_hex(5).upper()
        data = {
            "session": session_binding,
            "chat_id": chat_id,
            "owner": self.owner,
            "code_sha256": hashlib.sha256(code.encode()).hexdigest(),
        }
        self.current(data)
        request, question = engine().household_speaker_request(thread, data, self.now(), code)
        try:
            state = self.timeline.create_thread(**request)
        except CheckpointConflict:
            return {"status": "pending", "new_message_sent": False}
        # One external attempt. A delivery exception remains uncertain and is not retried.
        self.delivery.deliver_text(question, expected_chat_id=chat_id)
        try:
            self.timeline.transition(
                thread_id=thread,
                expected_revision=state.revision,
                checkpoint_id=thread + ":sent",
                phase="awaiting_confirmation",
                status="active",
                event_type="VOICE_IDENTITY_QUESTION_SENT",
                occurred_at=self.now(),
                data={},
                deadline=state.deadline,
                require_unexpired=True,
            )
        except CheckpointConflict:
            pass  # A valid, very fast confirmation can overtake delivery acknowledgement.
        return {"status": "awaiting_confirmation", "new_message_sent": True}

    def confirm_message(self, turn, sender_id, chat_id):
        command = engine().household_speaker_command(self, turn, sender_id, chat_id)
        if command is None:
            return None
        accepted, code = command
        digest = hashlib.sha256(code.encode()).hexdigest()
        store = self.server.store
        with store._engine.begin() as connection:
            store._scope(connection)
            threads = list(
                connection.scalars(
                    sa.select(operational_events.c.thread_id).where(
                        operational_events.c.tenant_id == store.scope.tenant_id,
                        operational_events.c.installation_id
                        == store.scope.installation_id,
                        operational_events.c.event_type == "VOICE_IDENTITY_REQUESTED",
                        operational_events.c.payload["data"]["code_sha256"].astext
                        == digest,
                    ).limit(2)
                )
            )
        thread = threads[0] if len(threads) == 1 else None
        state = None
        if thread:
            state = self.timeline.load(thread)
            data = self.data(thread.removeprefix("voice-identity:"))
            try:
                self.current(data)
            except (ValueError, RuntimeError, OSError):
                state = None

        def decide(current, conflict=False):
            return engine().household_speaker_decision(
                thread, current, self.now(), turn.message_id, accepted, conflict)

        message, transition = decide(state)
        if transition and thread is not None:
            try:
                self.timeline.transition(**transition)
            except CheckpointConflict:
                message, _ = decide(self.timeline.load(thread), conflict=True)
        return GroundedReply(turn.conversation_id, turn.message_id, message, (),
                             turn.occurred_at, "voice-identity-local")

    def principal(self, session_binding):
        data = self.data(session_binding["session_id"])
        if data is None:
            return None
        if self.current(data) != session_binding:
            raise ValueError("Personal voice session binding differs")
        state = self.timeline.load(self.thread(session_binding["session_id"]))
        return self.owner if engine().household_speaker_personal(state, self.now()) else None

    def private_turn(self, session_binding, request_id, text, *, source_turn=None):
        principal = self.principal(session_binding)
        if principal is None:
            return None
        confirmation = None
        if source_turn is not None:
            confirmation = next(
                event
                for event in self.timeline.events(
                    self.thread(session_binding["session_id"])
                )
                if event.event_type == "VOICE_IDENTITY_CONFIRMED"
            )
        return engine().household_speaker_turn(
            session_binding, principal, request_id, text, self.now(), source_turn, confirmation)

    def work_return(self, binding, operation, **identity):
        turn = self.private_turn(
            binding, binding["session_id"], "Voice session control"
        )
        if turn is None:
            raise ValueError("Personal voice authority missing")
        if operation != "close":
            self.runtime.private_work_return(turn, "ensure_open")
        result = self.runtime.private_work_return(turn, operation, **identity)
        self.current(self.data(binding["session_id"]))
        return result

    def personal_context(self, binding, payload):
        # Never reinterpret pre-verification speakers or in-flight household
        # request IDs as the verified owner's private conversation.
        from eva.adapters.postgres.operational_timeline import external_timeline_scope

        confirmed = next(
            e.occurred_at
            for e in self.timeline.events(self.thread(binding["session_id"]))
            if e.event_type == "VOICE_IDENTITY_CONFIRMED"
        )
        prefix = "voice:" + binding["session_id"] + ":"
        requested = {
            prefix + str(item.message_id)
            for item in (*payload.active_work, *payload.work_results)
        }
        known = set()
        if requested:
            scope = external_timeline_scope(
                binding["tenant_id"], binding["installation_id"], "voice scope required"
            )
            timeline = PostgresOperationalTimeline(self.server.store._engine, scope)
            with self.server.store._engine.begin() as connection:
                timeline._scope(connection)
                known = set(
                    connection.scalars(
                        sa.select(
                            operational_events.c.payload["data"]["message_id"].astext
                        ).where(
                            operational_events.c.tenant_id == scope.tenant_id,
                            operational_events.c.installation_id
                            == scope.installation_id,
                            operational_events.c.event_type == "INGRESS_COMMITTED",
                            operational_events.c.payload["data"]["principal_id"].astext
                            == self.owner,
                            operational_events.c.payload["data"][
                                "message_id"
                            ].astext.in_(requested),
                        )
                    )
                )
        update = engine().household_speaker_context(payload, prefix, known, confirmed)
        return payload.model_copy(update=update)

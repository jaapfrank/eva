"""Owner-bound LiveKit connector endpoint; no client-selectable principal."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
import json
from queue import SimpleQueue
from threading import Event, Thread
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_voice import DashboardVoice
from eva.adapters.api.dashboard_conversation import grounded_reply_wire, _record_stream_failure
from eva.application.conversation import ConversationTurn, RecentConversationMessage, stream_conversation_text, silent_completion_scope
from eva.application.voice_context import VoiceContext, voice_context
from eva.application.voice_origin import VoiceOrigin, origin_scope

class HeardMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=16000)
    occurred_at: str
    interrupted: bool = False
    playback_status: Literal["completed", "interrupted", "unconfirmed"] | None = None

class ActiveWork(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: UUID
    text: str = Field(min_length=1, max_length=4096)

class WorkResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: UUID
    text: str = Field(min_length=1, max_length=16000)

class VoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    message_id: UUID
    text: str = Field(min_length=1, max_length=4096)
    recent: list[HeardMessage] = Field(default_factory=list, max_length=24)
    active_work: list[ActiveWork] = Field(default_factory=list, max_length=8)
    work_results: list[WorkResult] = Field(default_factory=list, max_length=4)
    # Existing streaming clients keep their provisional text. Literal speech
    # consumes only committed replies and explicit spoken updates.
    stream_deltas: bool = Field(default=True, strict=True)

class PrivateReturnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    work_id: str | None = Field(default=None, min_length=1, max_length=240)
    operation_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

def install_voice_turns(app: FastAPI, *, access: DashboardAccess,
                        runtime, config: DashboardVoice | None) -> None:
    def admit(request: Request):
        if config is None or access.token is None:
            raise HTTPException(503, "voice session unavailable")
        access.require(request)
        try:
            grant = config.issue_session()
            config.check(grant)
            return grant
        except ValueError:
            raise HTTPException(403, "voice authority unavailable") from None

    @app.post("/internal/v1/voice-session/work/{operation}")
    def work_return(request: Request, operation: str, payload: PrivateReturnRequest):
        grant = admit(request)
        if operation not in {"open", "close", "renew", "poll", "authorize", "ack"}:
            raise HTTPException(422, "invalid private return operation")
        basic = operation in {"open", "close", "renew", "poll"}
        if (request.query_params
                or (basic and (payload.work_id is not None or payload.operation_id is not None))
                or (not basic and (payload.work_id is None or payload.operation_id is None))):
            raise HTTPException(422, "invalid private return identity")
        turn = ConversationTurn.private(grant.tenant_id, grant.installation_id,
            grant.principal_id, f"voice:{payload.session_id}", f"return:{payload.session_id}",
            "Werkresultaat", datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        try:
            result = runtime.private_work_return(turn, operation,
                work_id=payload.work_id, operation_id=payload.operation_id)
            config.check(grant)
        except (ValueError, RuntimeError, OSError):
            raise HTTPException(403, "private return unavailable") from None
        return {"contract": "EvaPrivateWorkReturn/v1", **result}

    @app.get("/internal/v1/voice-session/ready")
    def ready(request: Request):
        admit(request)
        return {"contract": "EvaVoiceSessionReady/v1",
                "private_work_returns": getattr(runtime, "_delegated_work_owner_service", None) is not None}

    @app.post("/internal/v1/voice-session/respond")
    def respond(request: Request, payload: VoiceRequest):
        grant = admit(request)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        conversation_id = f"voice:{payload.session_id}"
        def message_id(value):
            return f"voice:{payload.session_id}:{value}"
        turn = ConversationTurn.private(
            grant.tenant_id, grant.installation_id, grant.principal_id,
            conversation_id, message_id(payload.message_id), payload.text, stamp,
        )
        return stream_voice_turn(runtime=runtime, payload=payload, turn=turn,
                                 message_id=message_id, check=lambda: config.check(grant),
                                 admit=runtime.admit_voice_turn)


def stream_voice_turn(*, runtime, payload: VoiceRequest, turn: ConversationTurn,
                      message_id, check, user_label: str = "Jaap", admit=None, request_identity=None,
                      check_private_effect: Callable[[], None] | None = None, origin: VoiceOrigin | None = None):
    """Shared task/context stream; callers must supply a server-admitted turn."""
    obs_ledger = getattr(runtime, "_household_observation", None)
    try:
        recent = tuple(RecentConversationMessage(
            role=user_label if item.role == "user" else "Eva",
            text=item.text, occurred_at=item.occurred_at,
            playback_status=(None if item.role == "user" else
                             item.playback_status or ("interrupted" if item.interrupted else "completed")),
        ) for item in payload.recent)
        if len({item.message_id for item in payload.active_work}) != len(payload.active_work):
            raise ValueError("duplicate work")
        if any(item.message_id == payload.message_id for item in payload.active_work):
            raise ValueError("self work")
    except ValueError:
        raise HTTPException(422, "voice context invalid") from None
    events: SimpleQueue = SimpleQueue()
    stream_closed = Event()
    delivery_closed = False
    def event(value):
        nonlocal delivery_closed
        if delivery_closed:
            return
        try:
            check()
        except (ValueError, RuntimeError, OSError):
            delivery_closed = True
            events.put({"type": "error", "code": "voice_authority_changed"})
            return
        events.put(value)
    def stop(target):
        check()
        runtime.request_turn_stop(replace(turn, message_id=target),
                                  request_message_id=turn.message_id + ":" + target[-36:])
    context = VoiceContext(recent=recent, request_identity=request_identity,
        active_work=tuple((message_id(item.message_id), item.text) for item in payload.active_work),
        stop=stop, event=event,
        known_results=tuple((message_id(item.message_id), item.text) for item in payload.work_results),
        allow_interim_speech=False, literal_speech=not payload.stream_deltas)
    def current_private_effect() -> None:
        if stream_closed.is_set() or delivery_closed or check_private_effect is None:
            raise ValueError("Private voice stream ended")
        check_private_effect()

    def run():
        nonlocal turn
        stage = "respond"
        try:
            check()
            if admit is not None:
                turn = admit(turn)
            if obs_ledger is not None:
                try:
                    norm_label = user_label.strip().lower()
                    owner_pid = getattr(runtime, "_dashboard_owner_principal_id", None)
                    if norm_label == "lola":
                        v_member = "family-lola"
                    elif norm_label == "jaap" or (owner_pid and turn.principal_id == owner_pid):
                        v_member = "owner-jaap"
                    elif str(turn.principal_id).startswith("household-device:"):
                        v_member = "household-shared"
                    else:
                        v_member = turn.principal_id
                    v_channel = "voice_realtime" if str(turn.conversation_id).startswith("voice:") else "native_speaker"
                    obs_ledger.record_turn(principal_id=v_member, channel=v_channel, used_model=True)
                except Exception:
                    pass
            text_stream = (stream_conversation_text(
                lambda text: event({"type": "delta", "text": text})
            ) if payload.stream_deltas else nullcontext())
            from eva.application.private_voice_effects import private_voice_effect_scope
            private_effect = (private_voice_effect_scope(turn, current_private_effect)
                              if check_private_effect is not None else nullcontext())
            with silent_completion_scope(), voice_context(context), text_stream, private_effect, origin_scope(turn, origin):
                reply = runtime.respond(turn)
            if reply.conversation_id != turn.conversation_id or reply.message_id != turn.message_id:
                raise ValueError("Voice reply crossed its request binding")
            event({"type": "final", "reply": grounded_reply_wire(reply)})
            stage = "after_response"
            check()
            runtime.after_response(turn, reply)
        except Exception as error:
            if stage == "respond":
                event({"type": "error", "code": "voice_turn_failed"})
                if obs_ledger is not None:
                    try:
                        obs_ledger.record_runtime_fault(critical=False)
                    except Exception:
                        pass
            _record_stream_failure(error, turn, stage)
    def stream():
        Thread(target=run, daemon=True, name="eva-voice-turn").start()
        try:
            while True:
                item = events.get()
                try:
                    check()
                except (ValueError, RuntimeError, OSError):
                    item = {"type": "error", "code": "voice_authority_changed"}
                yield json.dumps(item, ensure_ascii=False).encode() + b"\n"
                if item["type"] in {"final", "error"}:
                    return
        finally:
            stream_closed.set()
    return StreamingResponse(stream(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store"})

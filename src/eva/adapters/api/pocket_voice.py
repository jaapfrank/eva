"""Dedicated host ingress for a verified Pocket voice turn."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
import json
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from eva.adapters.api.dashboard_conversation import record_conversation_failure
from eva.application.conversation import ConversationTurn, silent_completion_scope
from eva.application.private_voice_effects import private_voice_effect_scope


def install_pocket_voice(
    app: FastAPI, *, runtime, tenant_id: str, installation_id: str, principal_id: str,
    claim: Callable[[str, str], UUID],
    check: Callable[[str, str, UUID], None],
) -> None:
    @app.post("/internal/v1/pocket-voice/turn")
    async def turn(request: Request) -> JSONResponse:
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(403, "host Pocket voice only")
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or len(auth) != 50:
            raise HTTPException(403, "host Pocket voice only")
        payload = bytearray()
        async for part in request.stream():
            if len(payload) + len(part) > 8000:
                raise HTTPException(413, "Pocket voice input too large")
            payload.extend(part)
        try:
            body = json.loads(payload)
            text = body.get("text") if isinstance(body, dict) and body.keys() == {"text"} else None
            if not isinstance(text, str) or not text.strip() or len(text) > 1800:
                raise ValueError("invalid private voice input")
            digest = sha256(text.encode("utf-8")).hexdigest()
        except (ValueError, RecursionError):
            raise HTTPException(400, "invalid private voice input") from None
        ticket = auth[7:]

        def answer() -> JSONResponse:
            try:
                device = claim(ticket, digest)
                check(ticket, digest, device)
            except Exception:
                raise HTTPException(403, "Pocket voice authority unavailable") from None
            source = ConversationTurn.private(
                tenant_id, installation_id, principal_id, f"voice:pocket:{device.hex}",
                f"voice:pocket:{uuid4()}", text, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            try:
                def check_effect() -> None:
                    try:
                        check(ticket, digest, device)
                    except Exception:
                        raise ValueError("Pocket voice authority unavailable") from None
                check_effect()
                source = runtime.admit_voice_turn(source)
                with silent_completion_scope(), private_voice_effect_scope(source, check_effect):
                    reply = runtime.respond(source)
                check_effect()
                if reply.conversation_id != source.conversation_id or reply.message_id != source.message_id:
                    raise ValueError("Pocket voice result crossed its request binding")
            except Exception as error:
                record_conversation_failure(error, source, "pocket_voice", transport="http")
                raise HTTPException(409, "Pocket result unconfirmed") from None
            try:
                runtime.after_response(source, reply)
            except Exception as error:
                # The answer is already committed; do not convert it to a retry.
                record_conversation_failure(error, source, "pocket_after_response", transport="http")
            return JSONResponse({"text": reply.text}, headers={"Cache-Control": "no-store"})

        return await run_in_threadpool(answer)

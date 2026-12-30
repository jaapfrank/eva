"""Small HTTP surface for health and memory-backed Presence recall."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, AsyncContextManager, Callable, Protocol, cast
from uuid import UUID

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

_PRE_LLM_VAULT_CMD_RE = re.compile(r"^/(?:kluis|wachtwoord)(?:@\w+)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)

from eva.adapters.api.cockpit import cockpit_progress
from eva.adapters.api.dashboard_assets import DASHBOARD_ASSETS, DASHBOARD_ENTRY
from eva.adapters.api.dashboard_conversation import (
    schedule_reply_observation, room_observer,
    DASHBOARD_CONVERSATION_HTML,
    conversation_stream_response,
    dashboard_stream_response,
    grounded_reply_wire,
    record_conversation_failure,
)
from eva.adapters.api.dashboard_initiatives import install_dashboard_initiatives
from eva.adapters.api.dashboard_work import install_dashboard_work
from eva.adapters.api.dashboard_memory import install_dashboard_memory
from eva.adapters.api.browser_session import BrowserSession, install_browser_session_routes
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.runtime_source import install_runtime_source_route
from eva.adapters.api.native_voice import NativeVoiceService, install_native_voice
from eva.adapters.api.dashboard_voice import DashboardVoice, install_dashboard_voice

from eva.adapters.local_tokenizer import native_text
from eva.application.task_runtime import engine
from eva.application.conversation import (
    ConversationConflict,
    ConversationObservationBinding,
    ConversationTurn,
    GroundedReply,
    RecentConversationMessage,
)
from eva.application.identity_drafts import identity_presentation_diff
from eva.application.soul_markdown import (
    SoulMarkdownError,
    soul_markdown_sha256,
    soul_markdown_preview,
)
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.identity import IdentityPack, IdentityPackDraft
from eva.application.memory import (
    ConversationMemoryDocument,
    MemoryRetentionReceipt,
    PresenceMemory,
    RecallCurrentFacts,
)
from eva.application.memory_audience import (
    memory_audience_from_wire,
)
from eva.application.people_memory_overview import PeopleMemoryOverview
from eva.contracts.workboard import WorkBoard
from eva.application.research import ResearchArtifact
from eva.application.free_will import ProactiveExpressionClaim
from eva.application.durable_goals import (
    DurableGoalError,
    DurableGoalSpec,
    DurableGoalState,
    GoalWakeCondition,
)


def _private_json(payload: Any) -> JSONResponse:
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def _api_input(operation: str, payload: dict[str, Any]) -> Any:
    try:
        return native_text().api_request(operation, payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def _accepts_ndjson(request: Request) -> bool:
    return engine().dashboard_ndjson(request.headers.get("accept", ""))


@dataclass(frozen=True, slots=True)
class RuntimeHealth:
    ready: bool
    database: str
    memory_projection: str
    detail: str | None = None
    model_provider: str = "unknown"


class MemoryRecallRuntime(Protocol):
    def health(self) -> RuntimeHealth: ...

    def recall(self, query: RecallCurrentFacts) -> PresenceMemory: ...

    def retain(
        self, document: ConversationMemoryDocument
    ) -> MemoryRetentionReceipt: ...

    def admit_turn_audience(self, turn: ConversationTurn) -> None: ...

    def respond(
        self,
        turn: ConversationTurn,
        recent_messages: tuple[RecentConversationMessage, ...] = (),
    ) -> GroundedReply: ...

    def after_response(self, turn: ConversationTurn, reply: GroundedReply) -> None: ...

    def latest_current_research(
        self, tenant_id: str, installation_id: str, principal_id: str
    ) -> ResearchArtifact | None: ...

    def admit_durable_goal(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        goal: DurableGoalSpec,
    ) -> DurableGoalState: ...

    def cancel_durable_goal(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        goal_id: str,
        owner_id: str,
        reason: str,
        occurred_at: datetime,
    ) -> DurableGoalState: ...

    def durable_goal_state(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        goal_id: str,
        owner_id: str,
    ) -> DurableGoalState | None: ...


def _query_from_wire(payload: dict[str, Any]) -> RecallCurrentFacts:
    return engine().dashboard_memory_input(payload, True, RecallCurrentFacts, memory_audience_from_wire)


def _document_from_wire(payload: dict[str, Any]) -> ConversationMemoryDocument:
    return engine().dashboard_memory_input(payload, False, ConversationMemoryDocument, memory_audience_from_wire)


def _turn_from_wire(
    payload: dict[str, Any],
) -> tuple[ConversationTurn, tuple[RecentConversationMessage, ...]]:
    from eva.application.conversation_reply import ConversationReplyContext

    return engine().dashboard_wire_turn(
        payload, memory_audience_from_wire, ConversationTurn, ConversationObservationBinding,
        RecentConversationMessage, ConversationReplyContext,
    )


def _memory_payload(memory: PresenceMemory) -> dict[str, Any]:
    return engine().dashboard_result(memory, True)


def _durable_goal_from_wire(raw: object) -> DurableGoalSpec:
    return engine().dashboard_goal(raw, DurableGoalSpec, GoalWakeCondition)


def _durable_goal_payload(state: DurableGoalState) -> dict[str, Any]:
    return engine().dashboard_goal_payload(state)


def create_app(
    runtime: MemoryRecallRuntime,
    *,
    dashboard_access_token: str | None = None,
    dashboard_identity_loader: Callable[[], IdentityPack] | None = None,
    dashboard_voice: DashboardVoice | None = None,
    native_voice: NativeVoiceService | None = None,
    browser_session: BrowserSession | None = None,
    component_observer=None,
    database_available: Callable[[], bool] | None = None,
) -> FastAPI:
    start_background = getattr(runtime, "start_background_work", None)
    stop_background = getattr(runtime, "stop_background_work", None)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):  # type: ignore[no-untyped-def]
        embedded_cm = getattr(runtime, "embedded_lifespan", None)
        cm: AsyncContextManager[Any] = (
            cast(AsyncContextManager[Any], embedded_cm())
            if callable(embedded_cm)
            else nullcontext()
        )
        async with cm:
            if callable(start_background):
                start_background()
            try:
                yield
            finally:
                try:
                    if native_voice is not None:
                        await native_voice.close()
                finally:
                    if callable(stop_background):
                        stop_background()

    app = FastAPI(title="Eva Living Core", version="0.1.0", lifespan=lifespan)
    install_runtime_source_route(app, __file__)
    install_native_voice(app, native_voice)
    dashboard_access = DashboardAccess(dashboard_access_token)
    from eva.adapters.api.dashboard_health import install_dashboard_health
    install_dashboard_health(app, access=dashboard_access, runtime=runtime,
                             web_voice_configured=dashboard_voice is not None,
                             native_voice_configured=native_voice is not None,
                             observer=component_observer)
    install_browser_session_routes(app, access=dashboard_access, session=browser_session)
    install_dashboard_initiatives(app, access=dashboard_access, runtime=runtime)
    install_dashboard_work(app, access=dashboard_access, runtime=runtime)
    install_dashboard_memory(app, access=dashboard_access, runtime=runtime)
    from eva.adapters.api.dashboard_model_providers import install_dashboard_model_providers
    install_dashboard_model_providers(app, access=dashboard_access, runtime=runtime)
    from eva.adapters.api.dashboard_cortex import install_dashboard_cortex
    install_dashboard_cortex(app, access=dashboard_access, runtime=runtime)
    from eva.adapters.api.dashboard_holostage import install_dashboard_holostage
    install_dashboard_holostage(app, access=dashboard_access, runtime=runtime, voice_config=dashboard_voice)
    from eva.adapters.api.dashboard_household_observation import install_dashboard_household_observation
    install_dashboard_household_observation(app, access=dashboard_access, runtime=runtime)
    from eva.adapters.api.dashboard_packages import install_dashboard_packages
    install_dashboard_packages(app, access=dashboard_access, runtime=runtime)
    from eva.adapters.api.dashboard_whatsapp import install_dashboard_whatsapp
    install_dashboard_whatsapp(app, access=dashboard_access, runtime=runtime, media=dashboard_voice)
    install_dashboard_voice(app, access=dashboard_access, runtime=runtime, config=dashboard_voice)
    from eva.adapters.api.voice_turns import install_voice_turns
    install_voice_turns(app, access=dashboard_access, runtime=runtime, config=dashboard_voice)

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "alive"}

    def current_dashboard_identity():
        if dashboard_identity_loader is None:
            raise HTTPException(status_code=503, detail="active identity unavailable")
        try:
            identity = dashboard_identity_loader()
        except ValueError:
            raise HTTPException(status_code=503, detail="active identity unavailable")
        if identity.state != "current":
            raise HTTPException(status_code=503, detail="active identity unavailable")
        return identity

    @app.get("/readyz")
    def ready() -> dict[str, str | bool | None]:
        result = runtime.health()
        payload: dict[str, str | bool | None] = {
            "database": result.database,
            "detail": result.detail,
            "memory_projection": result.memory_projection,
            "model_provider": result.model_provider,
            "ready": result.ready,
        }
        if not result.ready:
            raise HTTPException(status_code=503, detail=payload)
        return payload

    @app.get("/internal/v1/dashboard/status")
    def dashboard_status(request: Request) -> JSONResponse:
        """Expose non-secret, read-only runtime status for the operator UI."""

        dashboard_access.require(request)
        result = runtime.health()
        return JSONResponse(
            {
                "contract": "EvaDashboardStatus/v1",
                "read_only": True,
                "runtime": {
                    "ready": result.ready,
                    "state": "ready" if result.ready else "not_ready",
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/internal/v1/dashboard/identity")
    def dashboard_identity(request: Request) -> JSONResponse:
        """Expose the verified active identity without a mutation surface."""

        dashboard_access.require(request)
        identity = current_dashboard_identity()
        return _private_json(native_text().api_identity(identity, canonical_sha256(identity)))

    @app.post("/internal/v1/dashboard/identity/diff")
    def dashboard_identity_diff(
        request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        """Preview a staged IdentityPack presentation change without storing it."""

        dashboard_access.require(request)
        identity = current_dashboard_identity()
        try:
            draft = IdentityPackDraft.model_validate(payload)
            differences = identity_presentation_diff(draft, identity)
        except ValueError:
            raise HTTPException(status_code=422, detail="identity draft is invalid")
        # The diff has verified this hash against the active identity.
        return _private_json(native_text().api_identity(draft, draft.base_pack_sha256, differences))

    @app.post("/internal/v1/dashboard/identity/soul-import/diff")
    def dashboard_identity_soul_import_diff(
        request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        """Preview a small human SOUL.md without retaining or activating it."""

        dashboard_access.require(request)
        draft_id, markdown = _api_input("soul", payload)
        identity = current_dashboard_identity()
        try:
            draft, differences = soul_markdown_preview(markdown, draft_id=draft_id, base=identity)
        except SoulMarkdownError:
            raise HTTPException(status_code=422, detail="SOUL.md import is invalid")
        return _private_json(native_text().api_identity(
            draft, draft.base_pack_sha256, differences, soul_markdown_sha256(markdown),
        ))

    def require_conversation_storage() -> None:
        # Keep setup/recovery available when PostgreSQL alone is offline.
        # Missing model credentials or optional memory must not hide these pages.
        if database_available is not None and not database_available():
            raise HTTPException(503, "Core conversation storage unavailable", headers={"Cache-Control": "no-store"})

    @app.get("/internal/v1/dashboard", response_class=HTMLResponse)
    def dashboard(request: Request) -> Response:
        """Serve the packaged React-admin owner dashboard."""

        dashboard_access.require(request)
        require_conversation_storage()
        asset = DASHBOARD_ASSETS[DASHBOARD_ENTRY]
        return Response(
            content=asset.content,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-src 'self'; img-src 'self' data:; font-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
                "Content-Type": asset.content_type,
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/internal/v1/dashboard/assets/{asset_name}")
    def dashboard_asset(request: Request, asset_name: str) -> Response:
        """Serve one exact hashed dashboard asset behind the owner gate."""

        dashboard_access.require(request)
        asset = DASHBOARD_ASSETS.get(f"assets/{asset_name}")
        if asset is None:
            raise HTTPException(status_code=404, detail="dashboard asset unavailable")
        return Response(
            content=asset.content,
            headers={
                "Cache-Control": "private, max-age=31536000, immutable",
                "Content-Security-Policy": "default-src 'none'",
                "Content-Type": asset.content_type,
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/internal/v1/dashboard/conversation", response_class=HTMLResponse)
    def dashboard_conversation(request: Request) -> HTMLResponse:
        """Serve the owner-only page for the bound private conversation."""

        dashboard_access.require(request)
        require_conversation_storage()
        return HTMLResponse(
            DASHBOARD_CONVERSATION_HTML,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'self' 'unsafe-inline' blob:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def buffered_response(
        submit: Callable[[], tuple[ConversationTurn, GroundedReply]],
        tasks: BackgroundTasks, started: float, *, room: Callable[[], str | None] | None = None,
    ) -> JSONResponse:
        audience = "owner" if room is None else "room"
        try:
            turn, reply = submit()
            if not isinstance(turn, ConversationTurn) or not isinstance(reply, GroundedReply):
                raise ValueError("conversation result is invalid")
        except ConversationConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=f"{audience} conversation is invalid") from error
        except RuntimeError as error:
            if room is None:
                ledger = getattr(runtime, "_household_observation", None)
                if ledger is not None:
                    try:
                        ledger.record_runtime_fault(critical=False)
                    except Exception:
                        pass
            raise HTTPException(status_code=503, detail=f"{audience} conversation unavailable") from error
        schedule_reply_observation(tasks, runtime, reply, started, room=room)
        tasks.add_task(runtime.after_response, turn, reply)
        return _private_json(grounded_reply_wire(reply, buffered_dashboard=True))

    @app.post("/internal/v1/dashboard/conversation/respond")
    def dashboard_conversation_respond(
        request: Request, payload: dict[str, Any], background_tasks: BackgroundTasks
    ) -> Response:
        """Submit one bound owner turn; browser input never sets its scope."""

        dashboard_access.require(request)
        text = _api_input("owner", payload)
        t0_cockpit = time.perf_counter()
        streaming = "application/x-ndjson" in request.headers.get("accept", "")
        vault_match = _PRE_LLM_VAULT_CMD_RE.match(text.strip())
        if vault_match is not None:
            obs_ledger = getattr(runtime, "_household_observation", None)
            hh = _runtime_household_settings()
            arg_tail = (vault_match.group(1) or "").strip()
            parts_v = arg_tail.split(maxsplit=1) if arg_tail else []
            if len(parts_v) < 2:
                vault_reply_text = (
                    "Gebruik: /kluis <apparaat-id> <wachtwoord-of-token> — "
                    "dit wordt vóór het taalmodel onderschept en buiten het gesprekslogboek versleuteld opgeslagen."
                )
            else:
                from eva.application.home_proprioception import HomeProprioceptionManager

                try:
                    meta = HomeProprioceptionManager(hh.directory).store_device_secret(
                        device_ref=parts_v[0],
                        raw_secret=parts_v[1],
                    )
                    vault_reply_text = (
                        f"🔐 Geheim veilig AES-256-GCM versleuteld opgeslagen in mijn kluis voor '{meta['device_id']}' "
                        "(volledig buiten het taalmodel en buiten het gesprekslogboek)."
                    )
                except ValueError as err:
                    vault_reply_text = f"Kon geheim niet in kluis opslaan: {err}"
            if obs_ledger is not None:
                try:
                    obs_ledger.record_reflex_hit(
                        latency_ms=(time.perf_counter() - t0_cockpit) * 1000.0
                    )
                    obs_ledger.record_turn(
                        principal_id="owner-jaap", channel="cockpit", used_model=False,
                        elapsed_ms=(time.perf_counter() - t0_cockpit) * 1000
                    )
                except Exception:
                    pass
            reply = GroundedReply(
                "dashboard:owner", f"vault-local:{secrets.token_hex(8)}", vault_reply_text, (),
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "vault-pre-llm",
            )
            if streaming:
                return StreamingResponse(
                    iter((native_text().api_stream_line("final", reply),)),
                    media_type="application/x-ndjson",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
                )
            return _private_json(grounded_reply_wire(reply, buffered_dashboard=True))
        respond_as_owner = getattr(runtime, "dashboard_turn", None)
        if not callable(respond_as_owner):
            raise HTTPException(
                status_code=503, detail="owner conversation unavailable"
            )
        if streaming:
            return dashboard_stream_response(runtime, text)
        owner_turn = cast(Callable[[str], tuple[ConversationTurn, GroundedReply]], respond_as_owner)
        return buffered_response(lambda: owner_turn(text), background_tasks, t0_cockpit)

    @app.post("/internal/v1/dashboard/conversation/room-respond")
    def dashboard_room_conversation_respond(
        request: Request, payload: dict[str, Any], background_tasks: BackgroundTasks
    ) -> Response:
        """Submit one shared-room or visitor turn isolated from private owner memory & tools."""

        dashboard_access.require(request)
        text = _api_input("room", payload)
        if _PRE_LLM_VAULT_CMD_RE.match(text.strip()) is not None:
            raise HTTPException(status_code=403, detail="vault commands require authenticated owner")
        build_room_turn = getattr(runtime, "build_shared_room_turn", None)
        if not callable(build_room_turn):
            raise HTTPException(status_code=503, detail="room conversation unavailable")
        try:
            turn = build_room_turn(
                text,
                audience_mode=str(payload["audience_mode"]),
                member_id=payload.get("member_id"),
            )
            if not isinstance(turn, ConversationTurn):
                raise ValueError("room conversation turn is invalid")
        except ValueError as error:
            raise HTTPException(status_code=422, detail="room conversation is invalid") from error
        except RuntimeError as error:
            raise HTTPException(status_code=503, detail="room conversation unavailable") from error
        observer = room_observer(turn, payload.get("member_id"), _runtime_household_settings)
        t0_room = time.perf_counter()
        if "application/x-ndjson" in request.headers.get("accept", ""):
            return conversation_stream_response(runtime, turn, (), observe_room=observer)
        return buffered_response(lambda: (turn, runtime.respond(turn)), background_tasks, t0_room, room=observer)

    @app.post("/internal/v1/dashboard/conversation/remember-voice")
    def dashboard_conversation_remember_voice(request: Request) -> None:
        dashboard_access.require(request)
        raise HTTPException(status_code=410, detail="Unbound voice retention is retired")

    @app.post("/internal/v1/dashboard/conversation/stop")
    def dashboard_conversation_stop(request: Request, payload: dict[str, Any]) -> JSONResponse:
        dashboard_access.require(request)
        if payload:
            raise HTTPException(status_code=422, detail="conversation stop is invalid")
        stop = getattr(runtime, "dashboard_stop_conversation", None)
        if not callable(stop):
            raise HTTPException(status_code=503, detail="conversation stop unavailable")
        try:
            count = stop()
            if type(count) is not int or count < 0:
                raise RuntimeError("invalid conversation stop result")
        except ConversationConflict as error:
            raise HTTPException(status_code=409, detail="conversation stop conflicted") from error
        except (RuntimeError, ValueError) as error:
            raise HTTPException(status_code=503, detail="conversation stop unavailable") from error
        return _private_json({
            "contract": "EvaDashboardConversationStop/v1",
            "requested_count": count,
        })

    @app.post("/internal/v1/dashboard/conversation/erase")
    def dashboard_conversation_erase(
        request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        """Erase one dashboard exchange under the server-bound owner scope."""

        dashboard_access.require(request)
        message_id = _api_input("erase", payload)
        erase = getattr(runtime, "dashboard_erase_conversation_message", None)
        if not callable(erase):
            raise HTTPException(
                status_code=503, detail="conversation erasure unavailable"
            )
        try:
            erased = erase(message_id)
            if not isinstance(erased, bool):
                raise RuntimeError("conversation erasure result is invalid")
        except ConversationConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="conversation erasure is invalid"
            ) from error
        except RuntimeError as error:
            raise HTTPException(
                status_code=503, detail="conversation erasure unavailable"
            ) from error
        return _private_json({
            "contract": "EvaDashboardConversationErasure/v1",
            "disposition": "erased" if erased else "already_requested",
            "message_sha256": hashlib.sha256(message_id.encode("utf-8")).hexdigest(),
        })

    @app.get("/internal/v1/dashboard/progress")
    def dashboard_progress(request: Request) -> JSONResponse:
        """Expose the maintained proof ladder without implying live runtime state."""

        dashboard_access.require(request)
        return _private_json(cockpit_progress())

    def dashboard_overview(request: Request, name: str, expected: type, detail: str) -> Any:
        dashboard_access.require(request)
        projection = getattr(runtime, name, None)
        if callable(projection):
            try:
                result = projection()
            except Exception as error:
                raise HTTPException(503, detail) from error
            if isinstance(result, expected):
                return result
        raise HTTPException(503, detail)

    @app.get("/internal/v1/dashboard/people-memory")
    def dashboard_people_memory(request: Request) -> JSONResponse:
        """Expose coarse family/memory states without content or identifiers."""

        overview = dashboard_overview(
            request, "dashboard_people_memory", PeopleMemoryOverview, "people and memory overview unavailable"
        )
        return _private_json(overview.to_payload())

    @app.get("/internal/v1/dashboard/workboard")
    def dashboard_workboard(request: Request) -> JSONResponse:
        """Expose a fixed local operator's field-minimized work cards."""

        workboard = dashboard_overview(
            request, "dashboard_workboard", WorkBoard, "workboard unavailable"
        )
        return _private_json(workboard.model_dump(mode="json"))

    @app.post("/internal/v1/dashboard/effects/stop")
    def dashboard_stop_effect(
        request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        """Persist one owner stop request; never claim an external undo."""

        dashboard_access.require(request)
        try:
            effect_intent_id = UUID(_api_input("effect", payload))
        except ValueError:
            raise HTTPException(status_code=422, detail="effect stop request is invalid")
        stop = getattr(runtime, "dashboard_stop_effect", None)
        if not callable(stop):
            raise HTTPException(status_code=503, detail="effect stop unavailable")
        try:
            result = stop(effect_intent_id)
            receipt = native_text().api_effect_receipt(result, str(effect_intent_id))
        except Exception as error:
            raise HTTPException(status_code=503, detail="effect stop unavailable") from error
        return _private_json(receipt)

    @app.post("/internal/v1/memory/recall")
    def recall(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            query = _query_from_wire(payload)
            return _memory_payload(runtime.recall(query))
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.put("/internal/v1/memory/documents")
    def retain(payload: dict[str, Any]) -> dict[str, str]:
        try:
            receipt = runtime.retain(_document_from_wire(payload))
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return {
            "bank_id": receipt.bank_id,
            "content_sha256": receipt.content_sha256,
            "contract": "EvaInternalMemoryRetentionReceipt/v1",
            "disposition": receipt.disposition,
            "document_id": receipt.document_id,
        }

    @app.post("/internal/v1/turns/stop")
    def stop_exact_turn(payload: dict[str, Any]) -> JSONResponse:
        # Same trusted connector boundary as /turns/respond; never a browser's
        # choice of principal. Runtime validates installation and current audience.
        try:
            wire, request_message_id = _api_input("turn_stop", payload)
            turn, _ = _turn_from_wire(wire)
            target_message_id = runtime.request_turn_stop(turn, request_message_id=request_message_id)
        except (KeyError, TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail="turn stop is invalid") from error
        except RuntimeError as error:
            raise HTTPException(status_code=503, detail="turn stop unavailable") from error
        result = {"contract": "EvaTurnStop/v1", "conversation_id": turn.conversation_id,
                  "message_id": target_message_id}
        if request_message_id is not None:
            result["stop_request_message_id"] = request_message_id
        return _private_json(result)

    @app.post("/internal/v1/turns/respond")
    def respond(
        payload: dict[str, Any], background_tasks: BackgroundTasks, request: Request
    ) -> Any:
        try:
            turn, recent_messages = _turn_from_wire(payload)
            runtime.admit_turn_audience(turn)
            if turn.conversation_id.startswith("telegram:"):
                chat_tail = turn.conversation_id.removeprefix("telegram:")
                if chat_tail.isdigit() and (user_id := int(chat_tail)) > 0:
                    delegated = getattr(runtime, "respond_telegram_delegated_work", None)
                    if callable(delegated):
                        delegated_reply = delegated(turn, telegram_user_id=user_id, chat_id=chat_tail)
                        if isinstance(delegated_reply, GroundedReply):
                            return grounded_reply_wire(delegated_reply)
            if turn.audience.kind == "private_person" and _accepts_ndjson(request):
                return conversation_stream_response(runtime, turn, recent_messages)
            reply = runtime.respond(turn, recent_messages)
        except ConversationConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except RuntimeError as error:
            try:
                record_conversation_failure(error, turn, "respond", transport="http")
            except Exception:
                pass  # A diagnostic sink must not change the existing failure response.
            raise HTTPException(
                status_code=503,
                detail="Eva's conversation model is tijdelijk unavailable",
            ) from error
        background_tasks.add_task(runtime.after_response, turn, reply)
        return grounded_reply_wire(reply)

    def _runtime_household_settings() -> Any:
        from eva.application.household_head_settings import HouseholdHeadSettings

        for attr in ("_model_provider_control", "_optional_model_providers"):
            ctrl = getattr(runtime, attr, None)
            settings_obj = getattr(ctrl, "settings", None)
            directory = getattr(settings_obj, "directory", None)
            if directory is not None:
                return HouseholdHeadSettings(directory)
        return HouseholdHeadSettings()

    @app.get("/internal/v1/telegram/bindings/active")
    def get_active_telegram_bindings() -> JSONResponse:
        return _private_json(_runtime_household_settings().active_telegram_bindings())

    @app.post("/internal/v1/telegram/bindings/sync")
    def sync_active_telegram_bindings(payload: dict[str, Any]) -> JSONResponse:
        hh = _runtime_household_settings()
        bot_username = str(payload.get("bot_username") or "").strip()
        if bot_username:
            hh.register_bot_username(bot_username, force=False)
        return _private_json(hh.active_telegram_bindings())

    @app.post("/internal/v1/telegram/invites/redeem")
    def redeem_telegram_invite(payload: dict[str, Any]) -> JSONResponse:
        raw_token, tg_uid, first_name, username = _api_input("invite", payload)
        redeemed = _runtime_household_settings().redeem_telegram_invite(
            raw_token=raw_token, telegram_user_id=tg_uid, first_name=first_name, username=username,
        )
        return _private_json({"admitted": False} if redeemed is None else redeemed)

    def _verify_telegram_bridge_hmac(request: Request) -> None:
        token_file = (
            os.environ.get("EVA_TELEGRAM_BOT_TOKEN_FILE", "").strip()
            or "/run/secrets/telegram_bot_token"
        )
        path_obj = Path(token_file)
        if not path_obj.is_file():
            raise HTTPException(
                status_code=503,
                detail="Telegram-brugauthenticatie niet geconfigureerd",
            )
        bot_token = path_obj.read_text(encoding="utf-8").strip()
        if not bot_token:
            raise HTTPException(
                status_code=503,
                detail="Telegram-brugauthenticatie niet geconfigureerd",
            )
        expected_proof = hmac.new(
            bot_token.encode("utf-8"),
            b"EvaTelegramVaultAuth/v1",
            hashlib.sha256,
        ).hexdigest()
        given_proof = request.headers.get("x-eva-telegram-bridge-proof", "").strip()
        if not given_proof or not hmac.compare_digest(given_proof, expected_proof):
            raise HTTPException(
                status_code=403,
                detail="Ongeldige Telegram-brugauthenticatie",
            )

    @app.post("/internal/v1/telegram/vault/store")
    def store_telegram_vault_secret(payload: dict[str, Any], request: Request) -> JSONResponse:
        required = {"telegram_user_id", "chat_id", "device_id", "secret_value"}
        if not required <= payload.keys() <= required | {"message_deleted"}:
            raise HTTPException(status_code=422, detail="invalid vault store request")
        _verify_telegram_bridge_hmac(request)
        tg_uid, chat_id, dev_id, secret_raw, msg_deleted = _api_input("vault", payload)
        hh = _runtime_household_settings()
        # Bind sender and private destination to the same current owner read.
        owner = hh.owner_telegram_id
        if tg_uid != owner or chat_id != str(owner):
            raise HTTPException(status_code=403, detail="Alleen het gezinshoofd mag geheimen in de kluis opslaan")
        from eva.application.home_proprioception import HomeProprioceptionManager

        hp = HomeProprioceptionManager(hh.directory)
        try:
            meta = hp.store_device_secret(
                device_ref=dev_id,
                raw_secret=secret_raw,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        delete_note = (
            "je bericht met het wachtwoord is direct uit de chat gewist"
            if msg_deleted
            else "⚠️ verwijder je oorspronkelijke bericht nog even handmatig uit Telegram"
        )
        reply_text = (
            f"🔐 Geheim veilig AES-256-GCM versleuteld opgeslagen in mijn kluis voor '{meta['device_id']}' "
            f"(buiten het taalmodel om; {delete_note})."
        )
        return _private_json({"stored": True, "device_id": meta["device_id"], "reply_text": reply_text})

    @app.post("/internal/v1/telegram/outbound-media/claim")
    def claim_telegram_outbound_media(payload: dict[str, Any], request: Request) -> JSONResponse:
        if payload.keys() != {"chat_id", "message_id"}:
            raise HTTPException(status_code=422, detail="invalid outbound media claim")
        _verify_telegram_bridge_hmac(request)
        chat_id, msg_id = _api_input("media", payload)
        claimed = None
        if chat_id == str(_runtime_household_settings().owner_telegram_id):
            from eva.application.outbound_media_claims import claim_telegram_outbound_photo

            claimed = claim_telegram_outbound_photo(f"telegram:{chat_id}:{msg_id}")
        return _private_json({"has_photo": False} if claimed is None else {"has_photo": True, **claimed})

    def goal_request(operation: str, payload: dict[str, Any], method: str) -> dict[str, Any]:
        try:
            arguments = engine().dashboard_goal_arguments(operation, payload, _durable_goal_from_wire)
            state = getattr(runtime, method)(**arguments)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            if isinstance(error, AttributeError) and operation != "cancel":
                raise
            raise HTTPException(status_code=422, detail=str(error)) from error
        except DurableGoalError as error:
            if operation == "state":
                raise
            raise HTTPException(status_code=409, detail=str(error)) from error
        if operation == "state" and state is None:
            raise HTTPException(status_code=404, detail="durable goal not found")
        return _durable_goal_payload(state)

    @app.post("/internal/v1/goals/admit")
    def admit_durable_goal(payload: dict[str, Any]) -> dict[str, Any]:
        return goal_request("admit", payload, "admit_durable_goal")

    @app.post("/internal/v1/goals/cancel")
    def cancel_durable_goal(payload: dict[str, Any]) -> dict[str, Any]:
        return goal_request("cancel", payload, "cancel_durable_goal")

    @app.post("/internal/v1/goals/state")
    def durable_goal_state(payload: dict[str, Any]) -> dict[str, Any]:
        return goal_request("state", payload, "durable_goal_state")

    @app.post("/internal/v1/proactive/outbox/claim")
    def claim_proactive_expression(response: Response) -> dict[str, Any] | None:
        claim = getattr(runtime, "claim_proactive_expression", None)
        if not callable(claim):
            raise HTTPException(status_code=501, detail="Proactive outbox unavailable")
        result = claim()
        if result is None:
            response.status_code = 204
            return None
        if not isinstance(result, ProactiveExpressionClaim):
            raise HTTPException(status_code=503, detail="Proactive outbox is invalid")
        return engine().dashboard_result(result, False)

    @app.post("/internal/v1/proactive/outbox/ack")
    def acknowledge_proactive_expression(payload: dict[str, Any]) -> dict[str, str]:
        acknowledge = getattr(runtime, "acknowledge_proactive_expression", None)
        if not callable(acknowledge):
            raise HTTPException(status_code=501, detail="Proactive outbox unavailable")
        if payload.keys() != {"channel", "provider_message_id", "revision", "thread_id"}:
            raise HTTPException(status_code=422, detail="Proactive receipt is invalid")
        try:
            acknowledge(**payload)
        except (KeyError, TypeError, ValueError) as error:
            raise HTTPException(
                status_code=422, detail="Proactive receipt is invalid"
            ) from error
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {"contract": "EvaProactiveExpressionReceipt/v1", "status": "accepted"}


    @app.get("/internal/v1/research/latest/download")
    def download_latest_current_research(
        tenant_id: str, installation_id: str, principal_id: str
    ) -> Response:
        if not all(
            value.strip() for value in (tenant_id, installation_id, principal_id)
        ):
            raise HTTPException(status_code=422, detail="research scope is incomplete")
        loader = getattr(runtime, "latest_current_research", None)
        if not callable(loader):
            raise HTTPException(
                status_code=501, detail="research artifacts unavailable"
            )
        artifact = loader(tenant_id, installation_id, principal_id)
        if artifact is None:
            raise HTTPException(status_code=404, detail="research artifact not found")
        return Response(
            content=artifact.content.encode("utf-8"),
            media_type="text/markdown",
            headers={
                "Content-Disposition": (
                    'attachment; filename="eva-research-'
                    f'{artifact.content_sha256[:16]}.md"'
                ),
                "ETag": f'"{artifact.content_sha256}"',
                "X-Eva-Research-Source-Count": str(len(artifact.sources)),
                "X-Eva-Researched-At": artifact.researched_at,
            },
        )

    return app


__all__ = ["MemoryRecallRuntime", "RuntimeHealth", "create_app"]

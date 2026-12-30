"""Small HTTP surface for health and memory-backed Presence recall."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import json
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
    soul_markdown_to_draft,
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
        return JSONResponse(
            {
                "contract": "EvaDashboardIdentity/v1",
                "read_only": True,
                "identity": {
                    "display_name": identity.display_name,
                    "identity_id": identity.identity_id,
                    "language": identity.language,
                    "pack_sha256": canonical_sha256(identity),
                    "pack_version": identity.pack_version,
                    "state": identity.state,
                    "temperament": identity.temperament,
                    "voice_style": {
                        "maximum_paragraphs": identity.voice_style.maximum_paragraphs,
                        "name": identity.voice_style.name,
                        "qualities": identity.voice_style.qualities,
                    },
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    def preview_changes(draft: IdentityPackDraft, identity: IdentityPack) -> list[dict[str, Any]]:
        return [
            {"field": item.field, "before": item.before, "after": item.after}
            for item in identity_presentation_diff(draft, identity)
        ]

    @app.post("/internal/v1/dashboard/identity/diff")
    def dashboard_identity_diff(
        request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        """Preview a staged IdentityPack presentation change without storing it."""

        dashboard_access.require(request)
        identity = current_dashboard_identity()
        try:
            draft = IdentityPackDraft.model_validate(payload)
            differences = preview_changes(draft, identity)
        except ValueError:
            raise HTTPException(status_code=422, detail="identity draft is invalid")
        return JSONResponse(
            {
                "contract": "EvaDashboardIdentityDiff/v1",
                "draft_id": draft.draft_id,
                "read_only": True,
                "base_pack_sha256": canonical_sha256(identity),
                "changes": differences,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/internal/v1/dashboard/identity/soul-import/diff")
    def dashboard_identity_soul_import_diff(
        request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        """Preview a small human SOUL.md without retaining or activating it."""

        dashboard_access.require(request)
        if set(payload) != {"draft_id", "soul_markdown"}:
            raise HTTPException(status_code=422, detail="SOUL.md import is invalid")
        draft_id = payload["draft_id"]
        markdown = payload["soul_markdown"]
        if not isinstance(draft_id, str) or not isinstance(markdown, str):
            raise HTTPException(status_code=422, detail="SOUL.md import is invalid")
        identity = current_dashboard_identity()
        try:
            draft = soul_markdown_to_draft(markdown, draft_id=draft_id, base=identity)
            differences = preview_changes(draft, identity)
        except SoulMarkdownError:
            raise HTTPException(status_code=422, detail="SOUL.md import is invalid")
        return JSONResponse(
            {
                "contract": "EvaSoulMarkdownImportPreview/v1",
                "draft_id": draft.draft_id,
                "read_only": True,
                "source_sha256": soul_markdown_sha256(markdown),
                "base_pack_sha256": canonical_sha256(identity),
                "changes": differences,
                "non_claims": [
                    "SOUL.md is not opgeslagen of geactiveerd.",
                    "SOUL.md kan geen prompt, tool, policy, geheugen of permissie wijzigen.",
                ],
            },
            headers={"Cache-Control": "no-store"},
        )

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

    @app.post("/internal/v1/dashboard/conversation/respond")
    def dashboard_conversation_respond(
        request: Request, payload: dict[str, Any], background_tasks: BackgroundTasks
    ) -> Response:
        """Submit one bound owner turn; browser input never sets its scope."""

        dashboard_access.require(request)
        if set(payload) != {"text"} or not isinstance(payload["text"], str):
            raise HTTPException(status_code=422, detail="owner conversation is invalid")
        obs_ledger = getattr(runtime, "_household_observation", None)
        t0_cockpit = time.perf_counter()
        vault_match = _PRE_LLM_VAULT_CMD_RE.match(payload["text"].strip())
        if vault_match is not None:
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
            now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            msg_id = f"vault-local:{secrets.token_hex(8)}"
            text_sha = hashlib.sha256(vault_reply_text.encode("utf-8")).hexdigest()
            streaming = "application/x-ndjson" in request.headers.get("accept", "")
            message = {
                "contract": "EvaInternalGroundedReply/v1" if streaming else "EvaDashboardGroundedReply/v1",
                "conversation_id": "dashboard:owner",
                "evidence_memory_ids": [],
                "generated_at": now_iso,
                "message_id": msg_id,
                "provider": "vault-pre-llm",
                "text": vault_reply_text,
                "text_sha256": text_sha,
            }
            if streaming:
                line = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
                return StreamingResponse(
                    iter((line,)),
                    media_type="application/x-ndjson",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
                )
            return JSONResponse(message, headers={"Cache-Control": "no-store"})
        respond_as_owner = getattr(runtime, "dashboard_turn", None)
        if not callable(respond_as_owner):
            raise HTTPException(
                status_code=503, detail="owner conversation unavailable"
            )
        if "application/x-ndjson" in request.headers.get("accept", ""):
            return dashboard_stream_response(runtime, payload["text"])
        try:
            turn, reply = respond_as_owner(payload["text"])
            if not isinstance(turn, ConversationTurn) or not isinstance(
                reply, GroundedReply
            ):
                raise ValueError("owner conversation result is invalid")
        except ConversationConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="owner conversation is invalid"
            ) from error
        except RuntimeError as error:
            if obs_ledger is not None:
                try:
                    obs_ledger.record_runtime_fault(critical=False)
                except Exception:
                    pass
            raise HTTPException(
                status_code=503, detail="owner conversation unavailable"
            ) from error
        schedule_reply_observation(background_tasks, runtime, reply, t0_cockpit)
        background_tasks.add_task(runtime.after_response, turn, reply)
        return JSONResponse(
            grounded_reply_wire(reply, buffered_dashboard=True),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/internal/v1/dashboard/conversation/room-respond")
    def dashboard_room_conversation_respond(
        request: Request, payload: dict[str, Any], background_tasks: BackgroundTasks
    ) -> Response:
        """Submit one shared-room or visitor turn isolated from private owner memory & tools."""

        dashboard_access.require(request)
        allowed_keys = {"text", "audience_mode", "member_id"}
        if (
            not set(payload).issubset(allowed_keys)
            or not isinstance(payload.get("text"), str)
            or payload.get("audience_mode") not in {"guest", "household_member"}
            or (
                payload.get("member_id") is not None
                and not isinstance(payload.get("member_id"), str)
            )
        ):
            raise HTTPException(status_code=422, detail="room conversation is invalid")
        if _PRE_LLM_VAULT_CMD_RE.match(payload["text"].strip()) is not None:
            raise HTTPException(status_code=403, detail="vault commands require authenticated owner")
        build_room_turn = getattr(runtime, "build_shared_room_turn", None)
        if not callable(build_room_turn):
            raise HTTPException(status_code=503, detail="room conversation unavailable")
        try:
            turn = build_room_turn(
                payload["text"],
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
        try:
            reply = runtime.respond(turn)
            if not isinstance(reply, GroundedReply):
                raise ValueError("room conversation result is invalid")
        except ConversationConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail="room conversation is invalid") from error
        except RuntimeError as error:
            raise HTTPException(status_code=503, detail="room conversation unavailable") from error
        schedule_reply_observation(background_tasks, runtime, reply, t0_room, room=observer)
        background_tasks.add_task(runtime.after_response, turn, reply)
        return JSONResponse(
            grounded_reply_wire(reply, buffered_dashboard=True),
            headers={"Cache-Control": "no-store"},
        )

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
        return JSONResponse({
            "contract": "EvaDashboardConversationStop/v1",
            "requested_count": count,
        }, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/dashboard/conversation/erase")
    def dashboard_conversation_erase(
        request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        """Erase one dashboard exchange under the server-bound owner scope."""

        dashboard_access.require(request)
        if set(payload) != {"message_id"}:
            raise HTTPException(
                status_code=422, detail="conversation erasure is invalid"
            )
        message_id = payload["message_id"]
        if (
            not isinstance(message_id, str)
            or not message_id.strip()
            or len(message_id) > 240
        ):
            raise HTTPException(
                status_code=422, detail="conversation erasure is invalid"
            )
        erase = getattr(runtime, "dashboard_erase_conversation_message", None)
        if not callable(erase):
            raise HTTPException(
                status_code=503, detail="conversation erasure unavailable"
            )
        try:
            erased = erase(message_id.strip())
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
        return JSONResponse(
            {
                "contract": "EvaDashboardConversationErasure/v1",
                "disposition": "erased" if erased else "already_requested",
                "message_sha256": hashlib.sha256(
                    message_id.strip().encode("utf-8")
                ).hexdigest(),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/internal/v1/dashboard/progress")
    def dashboard_progress(request: Request) -> JSONResponse:
        """Expose the maintained proof ladder without implying live runtime state."""

        dashboard_access.require(request)
        return JSONResponse(
            cockpit_progress(),
            headers={"Cache-Control": "no-store"},
        )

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
        return JSONResponse(
            overview.to_payload(),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/internal/v1/dashboard/workboard")
    def dashboard_workboard(request: Request) -> JSONResponse:
        """Expose a fixed local operator's field-minimized work cards."""

        workboard = dashboard_overview(
            request, "dashboard_workboard", WorkBoard, "workboard unavailable"
        )
        return JSONResponse(
            workboard.model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/internal/v1/dashboard/effects/stop")
    def dashboard_stop_effect(
        request: Request, payload: dict[str, Any]
    ) -> JSONResponse:
        """Persist one owner stop request; never claim an external undo."""

        dashboard_access.require(request)
        if set(payload) != {"effect_intent_id"}:
            raise HTTPException(
                status_code=422, detail="effect stop request is invalid"
            )
        raw_effect_intent_id = payload["effect_intent_id"]
        if not isinstance(raw_effect_intent_id, str):
            raise HTTPException(
                status_code=422, detail="effect stop request is invalid"
            )
        try:
            effect_intent_id = UUID(raw_effect_intent_id)
        except ValueError:
            raise HTTPException(
                status_code=422, detail="effect stop request is invalid"
            )
        stop = getattr(runtime, "dashboard_stop_effect", None)
        if not callable(stop):
            raise HTTPException(status_code=503, detail="effect stop unavailable")
        try:
            result = stop(effect_intent_id)
            if str(result.effect_intent_id) != str(effect_intent_id):
                raise ValueError("effect stop result crossed the requested intent")
            disposition = result.disposition
            message = result.message
            readback_required = result.readback_required
            if (
                not isinstance(disposition, str)
                or not isinstance(message, str)
                or not isinstance(readback_required, bool)
            ):
                raise ValueError("effect stop result is invalid")
        except Exception as error:
            raise HTTPException(
                status_code=503, detail="effect stop unavailable"
            ) from error
        return JSONResponse(
            {
                "contract": "EvaDashboardEffectStop/v1",
                "effect_intent_id": str(effect_intent_id),
                "disposition": disposition,
                "message": message,
                "readback_required": readback_required,
            },
            headers={"Cache-Control": "no-store"},
        )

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
            payload = dict(payload)
            request_message_id = payload.pop("stop_request_message_id", None)
            if request_message_id is not None and (
                not isinstance(request_message_id, str) or not request_message_id or len(request_message_id) > 240
            ):
                raise ValueError("stop request identity invalid")
            turn, _ = _turn_from_wire(payload)
            target_message_id = runtime.request_turn_stop(turn, request_message_id=request_message_id)
        except (KeyError, TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail="turn stop is invalid") from error
        except RuntimeError as error:
            raise HTTPException(status_code=503, detail="turn stop unavailable") from error
        return JSONResponse({"contract": "EvaTurnStop/v1", "conversation_id": turn.conversation_id,
                             "message_id": target_message_id,
                             **({} if request_message_id is None else {"stop_request_message_id": request_message_id})},
                            headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/turns/respond")
    def respond(
        payload: dict[str, Any], background_tasks: BackgroundTasks, request: Request
    ) -> Any:
        try:
            turn, recent_messages = _turn_from_wire(payload)
            runtime.admit_turn_audience(turn)
            chat_tail = turn.conversation_id.removeprefix("telegram:")
            if (
                turn.conversation_id.startswith("telegram:")
                and chat_tail.isdigit()
                and int(chat_tail) > 0
            ):
                delegated = getattr(runtime, "respond_telegram_delegated_work", None)
                if callable(delegated):
                    delegated_reply = delegated(
                        turn, telegram_user_id=int(chat_tail), chat_id=chat_tail
                    )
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
        hh = _runtime_household_settings()
        return JSONResponse(
            hh.active_telegram_bindings(),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/internal/v1/telegram/bindings/sync")
    def sync_active_telegram_bindings(payload: dict[str, Any]) -> JSONResponse:
        hh = _runtime_household_settings()
        if isinstance(payload, dict):
            bot_username = str(payload.get("bot_username") or "").strip()
            if bot_username:
                hh.register_bot_username(bot_username, force=False)
        return JSONResponse(
            hh.active_telegram_bindings(),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/internal/v1/telegram/invites/redeem")
    def redeem_telegram_invite(payload: dict[str, Any]) -> JSONResponse:
        if not {"token", "telegram_user_id"} <= set(payload) or (
            set(payload) - {"token", "telegram_user_id", "first_name", "username"}
        ):
            raise HTTPException(status_code=422, detail="invalid invite redeem request")
        raw_token = payload.get("token")
        tg_uid = payload.get("telegram_user_id")
        first_name = str(payload.get("first_name") or "")[:128]
        username = payload.get("username")
        if (
            not isinstance(raw_token, str)
            or not isinstance(tg_uid, int)
            or isinstance(tg_uid, bool)
            or tg_uid < 1
            or (username is not None and not isinstance(username, str))
        ):
            raise HTTPException(status_code=422, detail="invalid invite redeem parameters")
        hh = _runtime_household_settings()
        redeemed = hh.redeem_telegram_invite(
            raw_token=raw_token,
            telegram_user_id=tg_uid,
            first_name=first_name,
            username=username,
        )
        if redeemed is None:
            return JSONResponse({"admitted": False}, headers={"Cache-Control": "no-store"})
        return JSONResponse(redeemed, headers={"Cache-Control": "no-store"})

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
        if not {"telegram_user_id", "chat_id", "device_id", "secret_value"} <= set(payload) or (
            set(payload) - {"telegram_user_id", "chat_id", "device_id", "secret_value", "message_deleted"}
        ):
            raise HTTPException(status_code=422, detail="invalid vault store request")
        _verify_telegram_bridge_hmac(request)
        tg_uid = payload.get("telegram_user_id")
        chat_id = str(payload.get("chat_id") or "").strip()
        dev_id = str(payload.get("device_id") or "").strip()
        secret_raw = payload.get("secret_value")
        msg_deleted = payload.get("message_deleted", True)
        if (
            not isinstance(tg_uid, int)
            or isinstance(tg_uid, bool)
            or not isinstance(secret_raw, str)
            or not isinstance(msg_deleted, bool)
            or not dev_id
            or not secret_raw.strip()
        ):
            raise HTTPException(status_code=422, detail="invalid vault store parameters")
        hh = _runtime_household_settings()
        if tg_uid != hh.owner_telegram_id or chat_id != str(hh.owner_telegram_id):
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
        return JSONResponse(
            {"stored": True, "device_id": meta["device_id"], "reply_text": reply_text},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/internal/v1/telegram/outbound-media/claim")
    def claim_telegram_outbound_media(payload: dict[str, Any], request: Request) -> JSONResponse:
        if set(payload) != {"chat_id", "message_id"}:
            raise HTTPException(status_code=422, detail="invalid outbound media claim")
        _verify_telegram_bridge_hmac(request)
        chat_id = str(payload.get("chat_id") or "").strip()
        msg_id = payload.get("message_id")
        if not chat_id or not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id < 1:
            raise HTTPException(status_code=422, detail="invalid outbound media parameters")
        hh = _runtime_household_settings()
        if chat_id != str(hh.owner_telegram_id):
            return JSONResponse({"has_photo": False}, headers={"Cache-Control": "no-store"})
        from eva.application.outbound_media_claims import claim_telegram_outbound_photo

        claimed = claim_telegram_outbound_photo(f"telegram:{chat_id}:{msg_id}")
        if claimed is None:
            return JSONResponse({"has_photo": False}, headers={"Cache-Control": "no-store"})
        return JSONResponse(
            {"has_photo": True, **claimed},
            headers={"Cache-Control": "no-store"},
        )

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
        if set(payload) != {"channel", "provider_message_id", "revision", "thread_id"}:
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

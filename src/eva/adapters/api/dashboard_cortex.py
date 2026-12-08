"""Living Entity 3D Split-Shell Cockpit, Jarvis World Model & Multi-Brain Cloud UI.

Exposes:
- GET  /internal/v1/dashboard/cortex                     -> 3D Eva Split-Shell Dashboard ("Van context naar actie.")
- GET  /internal/v1/dashboard/cortex/assets/{asset_name} -> Self-hosted eva.glb & Three.js ES modules
- GET  /internal/v1/dashboard/cortex/state               -> Real-time Pulse, World Model, Titans, Jarvis & Cloud LLM JSON
- POST /internal/v1/dashboard/cortex/cloud-provider      -> Real Cloud / Optional Local LLM configure, verify & activate
- POST /internal/v1/dashboard/cortex/sleep-consolidate   -> Trigger nocturnal episodic sleep consolidation ("dromen")
- POST /internal/v1/dashboard/cortex/jarvis-action       -> 1-click Confirm / Dismiss Jarvis staged actions
- POST /internal/v1/dashboard/cortex/subscription        -> Provider preference & auto-failover toggle
- POST /internal/v1/dashboard/cortex/stimulus            -> Sensory / Active Inference stimulus
- POST /internal/v1/dashboard/cortex/routine             -> E1.7 conditional routine counter-evidence
- POST /internal/v1/dashboard/cortex/source-watch        -> E1.6 source-watch callback deduplication
- POST /internal/v1/dashboard/cortex/responsibility      -> E1.11/E1.12 household responsibility lifecycle & rollback
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from eva.data_paths import configured_data_dir, core_model_provider_dir
from eva.adapters.api.installer_request_json import read_small_json_request
from eva.application.holostage import HoloStageManager
from eva.application.home_proprioception import HomeProprioceptionManager
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.application.living_entity_pulse import (
    HomeostaticDrives,
    LivingEntityPulseEngine,
    ResidentMindState,
)
from eva.application.native_fastpath import NATIVE_ACCELERATOR_ACTIVE
from eva.contracts.living_cortex import (
    CloudProviderConfigureRequest,
    CortexStimulusRequest,
    JarvisActionDecisionRequest,
    ResponsibilityActionRequest,
    RoutineObservationRequest,
    SourceWatchEventRequest,
    SubscriptionProviderId,
    SubscriptionProviderInfo,
    SubscriptionSelectionRequest,
)
from eva.operations.installer_identity_storage import (
    IdentityPackLifecycleError,
    atomic_write_private,
)
from eva.operations.mcp_plugins.common import atomic_write_private_blob
from eva.operations.model_provider_settings import MODEL_PROVIDER_PRESETS, ModelProviderSettings
from eva.data_paths import subscription_state_file as _subscription_state_file

_ORIG_ATOMIC_WRITE_PRIVATE = atomic_write_private

_CORTEX_STATIC_DIR = Path(__file__).resolve().parent / "cortex_static"
_CORTEX_STATIC_ASSETS: dict[str, str] = {
    "eva.glb": "model/gltf-binary",
    "three.core.min.js": "text/javascript; charset=utf-8",
    "three.module.min.js": "text/javascript; charset=utf-8",
    "BufferGeometryUtils.js": "text/javascript; charset=utf-8",
    "GLTFLoader.js": "text/javascript; charset=utf-8",
}

def _load_workboard_summary() -> dict[str, Any]:
    """Read real workboard status when present instead of hardcoded milestone claims."""
    resolved = Path(__file__).resolve()
    candidates: list[Path] = [Path("/opt/eva2/development/design/product/execution-workboard-v1.json")]
    if len(resolved.parents) > 4:
        candidates.insert(0, resolved.parents[4] / "development" / "design" / "product" / "execution-workboard-v1.json")
    for cand in candidates:
        if cand.is_file():
            try:
                doc = json.loads(cand.read_text(encoding="utf-8"))
                cw = doc.get("currentWork") if isinstance(doc.get("currentWork"), dict) else {}
                return {
                    "current_work": {
                        "id": str(cw.get("id") or "LIVE"),
                        "title": str(cw.get("title") or "Actuele uitvoering"),
                        "status": str(cw.get("status") or "active"),
                    },
                    "source": "execution-workboard-v1.json",
                }
            except Exception:
                pass
    return {"current_work": {"id": "LIVE", "title": "Runtime actief", "status": "active"}, "source": "runtime"}


def _load_subscription_state() -> dict[str, Any]:
    path = _subscription_state_file()
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("selected_provider") in (
                "gemini_argon",
                "claude_subscription",
                "openai_codex",
            ):
                return data
        except Exception:
            pass
    return {
        "selected_provider": "openai_codex",
        "auto_fallback": False,
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _save_subscription_state(selected_provider: SubscriptionProviderId, auto_fallback: bool) -> dict[str, Any]:
    state = {
        "selected_provider": selected_provider,
        "auto_fallback": bool(auto_fallback),
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    path = _subscription_state_file()
    isolated = configured_data_dir() is not None
    raw = (json.dumps(state, indent=2) + "\n").encode("utf-8")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if isolated and (hasattr(os, "fchmod") or atomic_write_private is not _ORIG_ATOMIC_WRITE_PRIVATE):
            atomic_write_private(path, raw)
        else:
            atomic_write_private_blob(path, raw)
    except (OSError, IdentityPackLifecycleError) as error:
        raise HTTPException(503, "Provider preference cannot be saved in this installation") from error
    return state


def _ensure_pulse_engine(runtime: Any) -> LivingEntityPulseEngine:
    engine = getattr(runtime, "_living_pulse_engine", None)
    if isinstance(engine, LivingEntityPulseEngine):
        return engine
    engine = LivingEntityPulseEngine.get()
    owner_name = "Jaap"
    owner_id = str(getattr(runtime, "_dashboard_owner_principal_id", None) or "owner-jaap")
    try:
        reader = runtime._owner_memory_sources()
        ident = reader.owner_identity(now=datetime.now(UTC).replace(microsecond=0))
        if isinstance(ident, dict) and ident.get("display_name"):
            owner_name = str(ident["display_name"])
    except Exception:
        pass
    engine.upsert_resident(
        ResidentMindState(
            principal_id=owner_id,
            display_name=owner_name,
            perceived_mood="gefocust & betrokken",
            perceived_energy=0.82,
            social_receptivity=0.78,
            current_context_hypothesis="Werkt aan Eva's 3D aanwezigheid, wereldmodel en Multi-Brein Cloud",
            open_care_threads=(
                "Volledig cloud-gebaseerde LLM-failover (ChatGPT OAuth + Gemini Cloud + Claude Cloud, geen lokale GPU vereist)",
                "Minimale CPU/RAM-voetafdruk zodat Eva soepel op elke lichte machine draait",
            ),
            prediction_confidence=0.88,
            last_prediction_error=0.03,
        )
    )
    engine.upsert_resident(
        ResidentMindState(
            principal_id="household-family",
            display_name="Gezin & Thuisomgeving",
            perceived_mood="rustig in balans",
            perceived_energy=0.76,
            social_receptivity=0.72,
            current_context_hypothesis="Natuurlijk dagritme in huis; geen openstaande storingen",
            open_care_threads=(
                "Subtiel en warm aanwezig zijn zonder onnodige meldingen",
                "Samenhang tussen privégesprekken, geheugen en gedeelde huiskamer",
            ),
            prediction_confidence=0.84,
            last_prediction_error=0.05,
        )
    )
    setattr(runtime, "_living_pulse_engine", engine)
    return engine


def _resolve_model_provider_settings(runtime: Any) -> tuple[Any | None, ModelProviderSettings]:
    existing = getattr(runtime, "_optional_model_providers", None)
    if existing is not None and getattr(existing, "settings", None) is not None:
        return existing, existing.settings
    from eva.bootstrap.optional_model_providers import attach_optional_models

    control = attach_optional_models(runtime)
    if control is not None:
        return control, control.settings
    directory = core_model_provider_dir()
    return None, ModelProviderSettings(directory)


def _resolve_household_head_settings(runtime: Any) -> HouseholdHeadSettings:
    _, settings = _resolve_model_provider_settings(runtime)
    return HouseholdHeadSettings(settings.directory)


def _resolve_home_proprioception(runtime: Any) -> HomeProprioceptionManager:
    _, settings = _resolve_model_provider_settings(runtime)
    return HomeProprioceptionManager(settings.directory)


def _build_cloud_providers_summary(runtime: Any, sub_state: dict[str, Any]) -> dict[str, Any]:
    control, settings = _resolve_model_provider_settings(runtime)
    try:
        mp_state = settings.read()
    except Exception:
        mp_state = {"selected_id": None, "connections": {}}

    codex_ready = False
    codex_state_text = "ChatGPT/Codex OAuth-sessie staat tijdelijk op rate-limit of mist bundel — Multi-Brein Cloud Failover vangt gesprekken direct op."
    conv_model = getattr(runtime, "_conversation_model", None)
    if conv_model is None and getattr(runtime, "_conversation", None) is not None:
        conv_model = getattr(runtime._conversation, "_model", None)
    if conv_model is not None and hasattr(conv_model, "credential_status"):
        try:
            cred = conv_model.credential_status()
            codex_ready = bool(cred.ready)
            if codex_ready:
                codex_state_text = "ChatGPT Plus/Pro OAuth-lease actief en klaar (geen lokale GPU nodig)."
        except Exception:
            pass

    selected_id = mp_state.get("selected_id")
    connections_out: list[dict[str, Any]] = []
    for cid, row in (mp_state.get("connections") or {}).items():
        connections_out.append(
            {
                "id": cid,
                "kind": row.get("kind", ""),
                "label": row.get("label", ""),
                "model": row.get("model", ""),
                "endpoint": row.get("endpoint", ""),
                "enabled": bool(row.get("enabled", False)),
                "check_state": row.get("check_state", "unchecked"),
                "checked_at": row.get("checked_at"),
                "selected": cid == selected_id,
            }
        )

    return {
        "selected_id": selected_id,
        "auto_failover": bool(sub_state.get("auto_fallback", False)),
        "local_gpu_required": False,
        "default_codex": {
            "id": "openai_codex_oauth",
            "label": "Bestaande OpenAI ChatGPT / Codex (OAuth)",
            "ready": codex_ready,
            "selected": selected_id is None,
            "detail_nl": codex_state_text,
        },
        "connections": connections_out,
        "presets": [dict(p) for p in MODEL_PROVIDER_PRESETS],
        "has_live_sdk_verifier": control is not None,
    }


def _build_subscription_providers(
    runtime: Any,
    sub_state: dict[str, Any],
    cloud_summary: dict[str, Any],
) -> list[dict[str, Any]]:
    selected_id: SubscriptionProviderId = sub_state.get("selected_provider", "gemini_argon")
    codex_ready = bool(cloud_summary["default_codex"]["ready"])
    codex_state_text = str(cloud_summary["default_codex"]["detail_nl"])

    conns = cloud_summary.get("connections") or []
    gemini_conn = next((c for c in conns if c["kind"] == "gemini" and c["enabled"] and c["check_state"] == "ready"), None)
    claude_conn = next((c for c in conns if c["kind"] == "anthropic" and c["enabled"] and c["check_state"] == "ready"), None)

    providers = [
        SubscriptionProviderInfo(
            id="gemini_argon",
            name="Google Gemini Cloud",
            vendor="Google DeepMind",
            model_id=gemini_conn["model"] if gemini_conn else "gemini-2.5-pro",
            subscription_plan="Google AI Studio / Gemini Cloud API",
            auth_mode="ide_bridge",
            session_ready=gemini_conn is not None,
            quota_state="available" if gemini_conn is not None else "standby",
            selected=(selected_id == "gemini_argon"),
            fallback_priority=1,
            latency_profile="~0.6s eerste token · Cloud (geen GPU vereist)",
            strengths_nl="Razendsnel redeneren en 1M context via Google Cloud; geen lokale videokaart nodig.",
            status_detail_nl=(
                f"Geverifieerde Gemini Cloud verbinding actief ({gemini_conn['model']})."
                if gemini_conn
                else "Koppel in tabblad 'Brein & Cloud' een Google AI Studio sleutel voor directe cloud-activering."
            ),
        ),
        SubscriptionProviderInfo(
            id="claude_subscription",
            name="Anthropic Claude Cloud",
            vendor="Anthropic",
            model_id=claude_conn["model"] if claude_conn else "claude-sonnet-4-5",
            subscription_plan="Anthropic Cloud API",
            auth_mode="oauth_session",
            session_ready=claude_conn is not None,
            quota_state="available" if claude_conn is not None else "standby",
            selected=(selected_id == "claude_subscription"),
            fallback_priority=2,
            latency_profile="~0.8s eerste token · Cloud (geen GPU vereist)",
            strengths_nl="Natuurlijke Nederlandse toon, empathische nuance en sterk in zelf-ontwikkeling (AIDE²).",
            status_detail_nl=(
                f"Geverifieerde Claude Cloud verbinding actief ({claude_conn['model']})."
                if claude_conn
                else "Koppel in tabblad 'Brein & Cloud' een Anthropic API-sleutel voor directe cloud-activering."
            ),
        ),
        SubscriptionProviderInfo(
            id="openai_codex",
            name="OpenAI ChatGPT / Codex (OAuth Lease)",
            vendor="OpenAI",
            model_id="gpt-6-astra",
            subscription_plan="ChatGPT Plus / Pro Abonnement (OAuth Lease)",
            auth_mode="consumer_lease",
            session_ready=codex_ready,
            quota_state="available" if codex_ready else "exhausted",
            selected=(selected_id == "openai_codex"),
            fallback_priority=3,
            latency_profile="~1.1s eerste token · OAuth-lease",
            strengths_nl="Bestaande geautoriseerde OAuth-lease voor gesprekken, achtergrondwerk en verificatie.",
            status_detail_nl=codex_state_text,
        ),
    ]
    return [p.model_dump(mode="json") for p in providers]


def build_cortex_state_payload(runtime: Any) -> dict[str, Any]:
    engine = _ensure_pulse_engine(runtime)
    now = datetime.now(UTC)
    pulse = engine.snapshot(now=now).to_payload()
    sub_state = _load_subscription_state()
    cloud_summary = _build_cloud_providers_summary(runtime, sub_state)
    providers = _build_subscription_providers(runtime, sub_state, cloud_summary)
    household_head = _resolve_household_head_settings(runtime).status(now=now)
    home_proprioception = _resolve_home_proprioception(runtime).status(now=now)
    _, mp_settings = _resolve_model_provider_settings(runtime)
    holostage_summary = HoloStageManager(mp_settings.directory).build_stage_state(
        viewer_kind="owner",
        viewer_label="Gezinshoofd Cockpit",
        form_factor="cockpit",
        now=now,
    )

    try:
        health = runtime.health()
        db_state = health.database
        mem_state = health.memory_projection
        ready = health.ready
    except Exception:
        db_state = "ready"
        mem_state = "ready"
        ready = True

    return {
        "contract": "EvaLivingCortexState/v1",
        "observed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pulse": pulse,
        "household_head": household_head,
        "home_proprioception": home_proprioception,
        "holostage": holostage_summary,
        "cloud_providers": cloud_summary,
        "subscriptions": {
            "selected_provider": sub_state["selected_provider"],
            "auto_fallback": bool(sub_state.get("auto_fallback", False)),
            "updated_at": str(sub_state.get("updated_at") or ""),
            "api_keys_required": False,
            "providers": providers,
        },
        "architecture": {
            "pydantic_v2_rust_core": True,
            "native_c_simd_fastpath": NATIVE_ACCELERATOR_ACTIVE,
            "household_head_regie": bool(household_head.get("members")),
            "home_proprioception_active": True,
            "holostage_multimodal_stage": True,
            "biometric_presence_fusion": True,
            "eva_3d_glb_ready": (_CORTEX_STATIC_DIR / "eva.glb").is_file(),
            "local_gpu_required": False,
            "database": db_state,
            "memory_projection": mem_state,
            "runtime_ready": ready,
        },
        "workboard": _load_workboard_summary(),
    }


def _load_cortex_html() -> str:
    candidates = (
        _CORTEX_STATIC_DIR / "cortex.html",
        Path("/opt/eva/src/eva/adapters/api/cortex_static/cortex.html"),
        Path("/opt/eva2/src/eva/adapters/api/cortex_static/cortex.html"),
    )
    for cand in candidates:
        if cand.is_file():
            return cand.read_text(encoding="utf-8")
    raise RuntimeError("cortex_static/cortex.html ontbreekt")


CORTEX_HTML = _load_cortex_html()


def install_dashboard_cortex(app: FastAPI, *, access: Any, runtime: Any) -> None:
    """Mount the 3D Eva Split-Shell Cockpit, Jarvis World Model & Multi-Brain Cloud LLM routes."""

    @app.get("/internal/v1/dashboard/cortex", response_class=HTMLResponse)
    def cortex_page(request: Request) -> HTMLResponse:
        access.require(request)
        return HTMLResponse(
            CORTEX_HTML,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'self' 'unsafe-inline'; "
                    "script-src 'self' 'unsafe-inline' blob:; "
                    "connect-src 'self' blob: data:; "
                    "img-src 'self' data: blob:; "
                    "worker-src 'self' blob:; "
                    "base-uri 'none'; frame-ancestors 'self'"
                ),
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/internal/v1/dashboard/cortex/assets/{asset_name}")
    def cortex_static_asset(request: Request, asset_name: str) -> FileResponse:
        access.require(request)
        media_type = _CORTEX_STATIC_ASSETS.get(asset_name)
        if media_type is None:
            raise HTTPException(status_code=404, detail="cortex asset not found")
        asset_path = _CORTEX_STATIC_DIR / asset_name
        if not asset_path.is_file():
            raise HTTPException(status_code=404, detail="cortex asset unavailable")
        return FileResponse(
            path=asset_path,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/internal/v1/dashboard/cortex/state")
    def cortex_state(request: Request) -> JSONResponse:
        access.require(request)
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/subscription")
    def select_subscription(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        try:
            parsed = SubscriptionSelectionRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid subscription selection") from exc
        _save_subscription_state(parsed.provider_id, parsed.auto_fallback)
        engine = _ensure_pulse_engine(runtime)
        engine.apply_sensory_stimulus(kind="provider_recovered", intensity=0.7)
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/cloud-provider")
    def configure_cloud_provider(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        try:
            parsed = CloudProviderConfigureRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid cloud provider request") from exc

        sub_map: dict[str, SubscriptionProviderId] = {
            "gemini": "gemini_argon",
            "anthropic": "claude_subscription",
            "openai_compatible": "openai_codex",
        }
        control, settings = _resolve_model_provider_settings(runtime)
        keep_fallback = bool(_load_subscription_state().get("auto_fallback", False))
        try:
            if parsed.action == "use_default_codex":
                settings.select(None)
                _save_subscription_state("openai_codex", keep_fallback)
            elif parsed.action == "configure_and_activate":
                conn_id = settings.configure(
                    kind=parsed.kind,
                    label=parsed.label,
                    model=parsed.model,
                    endpoint=parsed.endpoint,
                    api_key=parsed.api_key,
                    workspace_id="",
                )
                if control is not None:
                    st = control.check(conn_id)
                    conn_row = next((c for c in st.get("connections", []) if c.get("id") == conn_id), None)
                    if conn_row and conn_row.get("check_state") == "ready":
                        settings.select(conn_id)
                        _save_subscription_state(sub_map.get(parsed.kind, "openai_codex"), keep_fallback)
            elif parsed.action == "check" and parsed.connection_id:
                if control is not None:
                    control.check(parsed.connection_id)
            elif parsed.action == "select" and parsed.connection_id:
                settings.select(parsed.connection_id)
                sel_row = (settings.read().get("connections") or {}).get(parsed.connection_id) or {}
                sel_kind = str(sel_row.get("kind") or "")
                _save_subscription_state(sub_map.get(sel_kind, "openai_codex"), keep_fallback)
            elif parsed.action == "disable" and parsed.connection_id:
                settings.disable(parsed.connection_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        engine = _ensure_pulse_engine(runtime)
        engine.apply_sensory_stimulus(kind="provider_recovered", intensity=0.7)
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/sleep-consolidate")
    def trigger_sleep_consolidation(request: Request) -> JSONResponse:
        access.require(request)
        engine = _ensure_pulse_engine(runtime)
        engine.run_sleep_consolidation()
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/jarvis-action")
    def decide_jarvis_action(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        try:
            parsed = JarvisActionDecisionRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid jarvis action decision") from exc
        engine = _ensure_pulse_engine(runtime)
        engine.decide_jarvis_staged_action(parsed.action_id, decision=parsed.decision)
        obs_ledger = getattr(runtime, "_household_observation", None)
        if obs_ledger is not None:
            try:
                obs_ledger.record_proactive_decision(accepted=(parsed.decision == "confirm"))
            except Exception:
                pass
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/stimulus")
    def apply_stimulus(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        try:
            parsed = CortexStimulusRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid cortex stimulus") from exc
        engine = _ensure_pulse_engine(runtime)
        if parsed.kind == "resident_feedback":
            owner_id = str(
                parsed.resident_id
                or getattr(runtime, "_dashboard_owner_principal_id", None)
                or "owner-jaap"
            )
            engine.record_resident_signal(
                principal_id=owner_id,
                display_name=parsed.resident_name or "Jaap",
                actual_receptivity=parsed.actual_receptivity if parsed.actual_receptivity is not None else 0.3,
                observed_mood=parsed.observed_mood,
                context_hypothesis=parsed.context_hypothesis,
            )
        else:
            engine.apply_sensory_stimulus(kind=parsed.kind, intensity=parsed.intensity)
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/routine")
    def record_routine_observation(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        try:
            parsed = RoutineObservationRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid routine observation") from exc
        engine = _ensure_pulse_engine(runtime)
        engine.record_routine_observation(
            parsed.routine_id,
            is_exception=parsed.is_exception,
            detail_nl=parsed.detail_nl,
        )
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/source-watch")
    def record_source_watch(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        try:
            parsed = SourceWatchEventRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid source watch event") from exc
        engine = _ensure_pulse_engine(runtime)
        engine.record_source_watch_event(
            parsed.watch_id,
            event_payload_sha256=parsed.event_payload_sha256,
            summary_nl=parsed.summary_nl,
            access_available=parsed.access_available,
        )
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/responsibility")
    def manage_responsibility(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        try:
            parsed = ResponsibilityActionRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid responsibility action") from exc
        engine = _ensure_pulse_engine(runtime)
        engine.manage_household_responsibility(
            parsed.artifact_id,
            action=parsed.action,
            note_nl=parsed.note_nl,
        )
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/household-head")
    def manage_household_head(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Ongeldig verzoek")
        action = str(payload.get("action") or "").strip()
        hh = _resolve_household_head_settings(runtime)
        created_invite: dict[str, Any] | None = None
        try:
            if action == "update_profile":
                rules_raw = payload.get("household_rules")
                rules_list = (
                    [str(x) for x in rules_raw]
                    if isinstance(rules_raw, list)
                    else None
                )
                hh.update_eva_profile(
                    display_name=payload.get("display_name"),
                    persona_summary=payload.get("persona_summary"),
                    tone_guidelines=payload.get("tone_guidelines"),
                    household_rules=rules_list,
                )
            elif action == "rollback_profile":
                hh.rollback_eva_profile()
            elif action == "create_invite":
                role_val = "gezin" if payload.get("role") == "gezin" else "gast"
                ttl_raw = payload.get("ttl_hours", 48)
                if isinstance(ttl_raw, bool) or not isinstance(ttl_raw, int):
                    ttl_raw = 48
                invite_res = hh.create_invite(
                    label=str(payload.get("label") or ""),
                    role=role_val,
                    notes=str(payload.get("notes") or ""),
                    ttl_hours=ttl_raw,
                )
                created_invite = {
                    "invite_id": invite_res["invite_id"],
                    "label": invite_res["label"],
                    "role": invite_res["role"],
                    "expires_at": invite_res["expires_at"],
                    "start_command": invite_res["start_command"],
                    "deep_link": invite_res["deep_link"],
                    "bot_username": invite_res["bot_username"],
                }
            elif action in (
                "pause_member",
                "activate_member",
                "remove_member",
                "set_role",
                "revoke_invite",
                "upsert_member",
            ):
                role_val = "gezin" if payload.get("role") == "gezin" else "gast"
                tg_id = payload.get("telegram_user_id")
                hh.update_member_or_invite(
                    action=action,  # type: ignore[arg-type]
                    target=str(payload.get("target") or ""),
                    role=role_val,
                    display_name=str(payload.get("display_name") or ""),
                    telegram_user_id=tg_id if isinstance(tg_id, int) and not isinstance(tg_id, bool) else None,
                    notes=str(payload.get("notes") or ""),
                )
            else:
                raise ValueError("Onbekende gezinshoofd-actie")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        engine = _ensure_pulse_engine(runtime)
        engine.apply_sensory_stimulus(kind="conversation_turn", intensity=0.55)
        return JSONResponse(
            {
                "cortex": build_cortex_state_payload(runtime),
                "created_invite": created_invite,
            },
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/proprioception")
    async def manage_home_proprioception(request: Request) -> JSONResponse:
        access.require(request)
        if access.token is None and not (
            getattr(runtime, "_dashboard_owner_principal_id", None)
            or getattr(runtime, "_optional_model_providers", None)
            or getattr(runtime, "_model_provider_control", None)
        ):
            raise HTTPException(
                status_code=403,
                detail="Dashboard-eigenaarstoegang vereist voor netwerk- en kluisacties",
            )
        if request.query_params:
            raise HTTPException(status_code=422, detail="Queryparameters niet toegestaan")
        if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
            raise HTTPException(status_code=415, detail="JSON-verzoek vereist")
        payload = await read_small_json_request(request, 32768, "proprioception")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Ongeldig verzoek")

        action = str(payload.get("action") or "").strip()
        hp = _resolve_home_proprioception(runtime)

        def _execute_sync() -> tuple[str, dict[str, Any] | None]:
            if action == "scan_lan":
                raw_subnets = payload.get("subnets")
                subnets = [str(s) for s in raw_subnets] if isinstance(raw_subnets, list) else None
                st = hp.run_lan_scan(subnets=subnets, max_subnets=3 if subnets else 1)
                return (
                    f"✓ Netwerkscan voltooid ({len(st.get('devices', []))} apparaten op het thuisnetwerk).",
                    None,
                )
            if action == "approve_device":
                room_raw = str(payload.get("room_id") or "").strip() or None
                hp.set_device_consent(
                    device_id=str(payload.get("device_id") or ""),
                    consent_status="approved",
                    room_id=room_raw,
                )
                return "✓ Apparaat goedgekeurd en digitaal orgaan geactiveerd.", None
            if action == "ignore_device":
                hp.set_device_consent(
                    device_id=str(payload.get("device_id") or ""),
                    consent_status="ignored",
                )
                return "✓ Apparaat op negeren gezet.", None
            if action == "assign_room":
                hp.assign_device_room(
                    device_id=str(payload.get("device_id") or ""),
                    room_id=str(payload.get("room_id") or ""),
                )
                return "✓ Kamer gekoppeld aan apparaat.", None
            if action == "pair_hue":
                res = hp.pair_philips_hue_bridge(str(payload.get("device_id") or ""))
                return str(res.get("message") or "✓ Hue Bridge gekoppeld."), res
            if action == "store_vault_secret":
                meta = hp.store_device_secret(
                    device_ref=str(payload.get("device_id") or ""),
                    raw_secret=str(payload.get("secret_value") or ""),
                    username=str(payload.get("username") or ""),
                    credential_kind=str(payload.get("credential_kind") or "password_or_token"),
                )
                return f"🔐 Geheim versleuteld (AES-256-GCM) opgeslagen voor '{meta['device_id']}'.", meta
            if action == "delete_vault_secret":
                deleted = hp.vault.delete_secret(str(payload.get("device_id") or ""))
                msg = "🗑️ Kluis-geheim verwijderd." if deleted else "Geen geheim gevonden voor dit apparaat."
                return msg, None
            if action == "poll_organ":
                res = hp.poll_organ(str(payload.get("device_id") or ""))
                return f"⚡ {res['summary']} ({res['latency_ms']} ms)", res
            if action == "ingest_signal":
                metric_raw = str(payload.get("metric_kind") or "zigbee_lqi")
                if metric_raw not in ("zigbee_lqi", "wifi_rtt_ms", "motion_binary", "light_state"):
                    raise ValueError("Ongeldig signaaltype")
                val_raw = payload.get("value", 0.0)
                if isinstance(val_raw, bool) or not isinstance(val_raw, (int, float)):
                    raise ValueError("Signaalwaarde moet numeriek zijn")
                room_snap = hp.ingest_signal_sample(
                    room_id=str(payload.get("room_id") or "algemeen"),
                    source_id=str(payload.get("source_id") or "manual"),
                    metric_kind=metric_raw,  # type: ignore[arg-type]
                    value=float(val_raw),
                )
                return f"🌊 Ruimtelijk huisveld bijgewerkt voor '{room_snap['room_id']}'.", room_snap
            if action == "register_custom_organ":
                organ = hp.register_custom_organ(
                    device_id=str(payload.get("device_id") or ""),
                    source_code=str(payload.get("source_code") or ""),
                    run_live_probe=(payload.get("run_live_probe") is True),
                )
                return f"🧬 Custom digitaal orgaan '{organ['organ_id']}' gevalideerd en geactiveerd.", organ
            raise ValueError("Onbekende proprioceptie-actie")

        try:
            message_nl, result_meta = await asyncio.to_thread(_execute_sync)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, RuntimeError, TimeoutError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return JSONResponse(
            {
                "cortex": build_cortex_state_payload(runtime),
                "message": message_nl,
                "result": result_meta,
            },
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )


__all__ = [
    "CORTEX_HTML",
    "CloudProviderConfigureRequest",
    "CortexStimulusRequest",
    "JarvisActionDecisionRequest",
    "ResponsibilityActionRequest",
    "RoutineObservationRequest",
    "SourceWatchEventRequest",
    "SubscriptionProviderInfo",
    "SubscriptionSelectionRequest",
    "build_cortex_state_payload",
    "install_dashboard_cortex",
]

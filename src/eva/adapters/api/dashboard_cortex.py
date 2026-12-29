"""Living Entity 3D Split-Shell Cockpit, Jarvis World Model & Multi-Brain Cloud UI.

Exposes:
- GET  /internal/v1/dashboard/cortex                     -> 3D Eva Split-Shell Dashboard ("Van context naar actie.")
- GET  /internal/v1/dashboard/cortex/assets/{asset_name} -> Self-hosted eva.glb & Three.js ES modules
- GET  /internal/v1/dashboard/cortex/state               -> Measured signal analysis and owner settings
- POST /internal/v1/dashboard/cortex/cloud-provider      -> Real Cloud / Optional Local LLM configure, verify & activate
- POST /internal/v1/dashboard/cortex/sleep-consolidate   -> Analyze recorded signals on request
- POST /internal/v1/dashboard/cortex/jarvis-action       -> 1-click Confirm / Dismiss Jarvis staged actions
- POST /internal/v1/dashboard/cortex/subscription        -> Provider preference & auto-failover toggle
- POST /internal/v1/dashboard/cortex/stimulus            -> Sensory / Active Inference stimulus
- Retired write routes return 410 after authentication and request validation.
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
from eva.adapters.api.dashboard_initiatives import require_private_view
from eva.adapters.api.installer_request_json import read_small_json_request
from eva.application.home_proprioception import HomeProprioceptionManager
from eva.application.task_runtime import engine as native_engine
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.application.living_entity_pulse import (
    LivingEntityPulseEngine,
)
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


def _save_subscription_state(selected_provider: SubscriptionProviderId, auto_fallback: bool, *, path: Path | None = None) -> dict[str, Any]:
    state = {
        "selected_provider": selected_provider,
        "auto_fallback": auto_fallback is True,
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    path = path or _subscription_state_file()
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
    conv_model = getattr(runtime, "_conversation_model", None)
    if conv_model is None and getattr(runtime, "_conversation", None) is not None:
        conv_model = getattr(runtime._conversation, "_model", None)
    if conv_model is not None and hasattr(conv_model, "credential_status"):
        try:
            cred = conv_model.credential_status()
            codex_ready = bool(cred.ready)
        except Exception:
            pass

    return native_engine().dashboard_cloud(
        mp_state, control, sub_state, codex_ready, [dict(p) for p in MODEL_PROVIDER_PRESETS],
    )


def _build_subscription_providers(
    runtime: Any,
    sub_state: dict[str, Any],
    cloud_summary: dict[str, Any],
) -> list[dict[str, Any]]:
    return native_engine().dashboard_subscriptions(sub_state, cloud_summary, SubscriptionProviderInfo)


def build_cortex_state_payload(runtime: Any) -> dict[str, Any]:
    engine = _ensure_pulse_engine(runtime)
    now = datetime.now(UTC)
    snapshot = engine.snapshot(now=now)
    pulse = {
        "observed_at": snapshot.observed_at,
        "analyzed_signals": snapshot.causal_graph.total_events_recorded if snapshot.causal_graph else None,
        "last_sleep_consolidation": snapshot.last_analysis.model_dump(mode="json") if snapshot.last_analysis else None,
        "jarvis_staged_actions": [card.model_dump(mode="json") for card in snapshot.jarvis_staged_actions],
    }
    sub_state = _load_subscription_state()
    cloud_summary = _build_cloud_providers_summary(runtime, sub_state)
    providers = _build_subscription_providers(runtime, sub_state, cloud_summary)
    household = _resolve_household_head_settings(runtime)
    household_head = household.status(now=now)
    if not household.state_file.is_file():
        household_head.update(members=[], updated_at=None)
    home_proprioception = _resolve_home_proprioception(runtime).status(now=now)
    try:
        health = runtime.health()
        db_state = health.database
        mem_state = health.memory_projection
        ready = health.ready
    except Exception:
        db_state = mem_state = "unknown"
        ready = None

    require_private_view()
    return {
        "contract": "EvaLivingCortexState/v1",
        "observed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pulse": pulse,
        "household_head": household_head,
        "home_proprioception": home_proprioception,
        "cloud_providers": cloud_summary,
        "subscriptions": {
            "selected_provider": sub_state["selected_provider"],
            "auto_fallback": sub_state.get("auto_fallback") is True,
            "updated_at": str(sub_state.get("updated_at") or ""),
            "api_keys_required": False,
            "providers": providers,
        },
        "architecture": {
            "pydantic_v2_rust_core": True,
            "native_c_simd_fastpath": False,  # Retain the v1 field for older dashboards.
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

    def current_state() -> JSONResponse:
        return JSONResponse(
            build_cortex_state_payload(runtime),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/dashboard/cortex", response_class=HTMLResponse)
    def cortex_page(request: Request) -> HTMLResponse:
        access.require(request)
        require_private_view()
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
        require_private_view()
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

    @app.get("/internal/v1/dashboard/cortex/analysis")
    def analysis(request: Request) -> JSONResponse:
        access.require(request)
        require_private_view()
        snapshot = _ensure_pulse_engine(runtime).snapshot()
        result = {"analyzed_signals": snapshot.causal_graph.total_events_recorded if snapshot.causal_graph else None,
                  "analyzed_at": snapshot.last_analysis.last_consolidated_at if snapshot.last_analysis else None}
        require_private_view()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/internal/v1/dashboard/cortex/state")
    def cortex_state(request: Request) -> JSONResponse:
        access.require(request)
        require_private_view()
        return current_state()

    @app.post("/internal/v1/dashboard/cortex/subscription")
    def select_subscription(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        require_private_view()
        try:
            parsed = SubscriptionSelectionRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid subscription selection") from exc
        control, _ = _resolve_model_provider_settings(runtime)
        if parsed.provider_id != "openai_codex" and control is not None and getattr(control, "external_spend_disabled", False):
            raise HTTPException(422, "external model spend is disabled")
        _save_subscription_state(parsed.provider_id, parsed.auto_fallback)
        _ensure_pulse_engine(runtime).apply_sensory_stimulus(kind="provider_recovered", intensity=0.7)
        return current_state()

    @app.post("/internal/v1/dashboard/cortex/cloud-provider")
    def configure_cloud_provider(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        require_private_view()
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
        conn_id = None
        keep_fallback = _load_subscription_state().get("auto_fallback") is True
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
                if control is not None and getattr(control, "external_spend_disabled", False):
                    control.require_budget(parsed.connection_id)
                settings.select(parsed.connection_id)
                sel_kind = settings.read()["connections"][parsed.connection_id]["kind"]
                _save_subscription_state(sub_map.get(sel_kind, "openai_codex"), keep_fallback)
            elif parsed.action == "disable" and parsed.connection_id:
                settings.disable(parsed.connection_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        result = build_cortex_state_payload(runtime)
        if conn_id is not None:
            result["configured_connection_id"] = conn_id
        return JSONResponse(
            result,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/cortex/sleep-consolidate")
    def trigger_sleep_consolidation(request: Request) -> JSONResponse:
        access.require(request)
        require_private_view()
        _ensure_pulse_engine(runtime).run_sleep_consolidation()
        return current_state()

    @app.post("/internal/v1/dashboard/cortex/jarvis-action")
    def decide_jarvis_action(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        require_private_view()
        try:
            parsed = JarvisActionDecisionRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid jarvis action decision") from exc
        engine = _ensure_pulse_engine(runtime)
        if engine.decide_jarvis_staged_action(parsed.action_id, decision=parsed.decision) is None:
            raise HTTPException(409, "proposal is no longer available")
        obs_ledger = getattr(runtime, "_household_observation", None)
        if obs_ledger is not None:
            try:
                obs_ledger.record_proactive_decision(accepted=(parsed.decision == "confirm"))
            except Exception:
                pass
        return current_state()

    @app.post("/internal/v1/dashboard/cortex/stimulus")
    def apply_stimulus(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        require_private_view()
        try:
            parsed = CortexStimulusRequest.model_validate(payload)
        except Exception as exc:
            raise HTTPException(status_code=422, detail="invalid cortex stimulus") from exc
        engine = _ensure_pulse_engine(runtime)
        native_engine().dashboard_stimulus(engine, parsed, runtime)
        return current_state()

    def retired(request, payload, model, label):
        access.require(request)
        require_private_view()
        try:
            model.model_validate(payload)
        except Exception as exc:
            raise HTTPException(422, f"invalid {label}") from exc
        raise HTTPException(410, "Deze oude bediening is vervallen. Er is niets gewijzigd.")

    @app.post("/internal/v1/dashboard/cortex/routine")
    def record_routine_observation(request: Request, payload: dict[str, Any]) -> JSONResponse:
        return retired(request, payload, RoutineObservationRequest, "routine observation")

    @app.post("/internal/v1/dashboard/cortex/source-watch")
    def record_source_watch(request: Request, payload: dict[str, Any]) -> JSONResponse:
        return retired(request, payload, SourceWatchEventRequest, "source watch event")

    @app.post("/internal/v1/dashboard/cortex/responsibility")
    def manage_responsibility(request: Request, payload: dict[str, Any]) -> JSONResponse:
        return retired(request, payload, ResponsibilityActionRequest, "responsibility action")

    @app.post("/internal/v1/dashboard/cortex/household-head")
    def manage_household_head(request: Request, payload: dict[str, Any]) -> JSONResponse:
        access.require(request)
        require_private_view()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Ongeldig verzoek")
        hh = _resolve_household_head_settings(runtime)
        try:
            created_invite = native_engine().dashboard_household(hh, payload)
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
        require_private_view()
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
            return native_engine().dashboard_device(hp, action, payload)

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

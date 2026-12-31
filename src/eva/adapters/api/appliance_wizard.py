"""User-friendly, LAN/loopback-gated wizard API & UI for Eva's character, modules, and appliance setup."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
from pathlib import Path
from stat import S_ISREG
from typing import Any, Mapping

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)

from eva.data_paths import runtime_data_dir
from eva.application.task_runtime import engine as _appliance_engine
from eva.adapters.api.appliance_recovery import recovery_html, requests_html_document
from eva.adapters.api.dashboard_work import is_private_work_path
from eva.adapters.api.runtime_source import install_runtime_source_route
from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
from eva.adapters.api.member_welcome_html import MEMBER_WELCOME_HTML
from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML
from eva.adapters.api.wall_wake import install_wall_wake, notice_local_wake
from eva.application.appliance_setup import DASHBOARD_DOCUMENT_PATHS, ApplianceSetupPort
from eva.application.pocket_browser import PocketBrowserPort, PocketBrowserRejected


_SESSION_COOKIE = "eva_appliance_session"
_WELCOME_COOKIE = "eva_welcome_stage"
_CORTEX_STATIC_DIR = Path(__file__).resolve().parent / "cortex_static"
_DASHBOARD_STATIC_DIR = Path(__file__).resolve().parent / "dashboard_static"
_ALLOWED_DASHBOARD_STATIC = {
    "eva-voice.js", "eva-wall-live.js", "vad-worklet.js", "eva-wall-overlay.js", "eva-wall-view.js",
    "eva-wake-local.js", "eva-wake-local.wasm", "eva-wake-local.bin", "eva-webrtc-aec3.js", "eva-webrtc-aec3.wasm",
}
_STAGE_ASSETS: dict[str, str] = {
    "eva.glb": "model/gltf-binary",
    "three.module.min.js": "application/javascript",
    "three.core.min.js": "application/javascript",
    "GLTFLoader.js": "application/javascript",
    "BufferGeometryUtils.js": "application/javascript",
}
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; connect-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_STAGE_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' data: blob:; frame-src 'self' blob: data:; "
        "connect-src 'self' ws: wss: data: blob:; "
        "worker-src 'self' blob:; base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

_POCKET_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs>
    <radialGradient id="evaG" cx="38%" cy="32%" r="68%">
      <stop offset="0%" stop-color="#38bdf8"/>
      <stop offset="55%" stop-color="#0ea5e9"/>
      <stop offset="100%" stop-color="#0f172a"/>
    </radialGradient>
  </defs>
  <rect width="512" height="512" rx="112" fill="#050914"/>
  <circle cx="256" cy="256" r="168" fill="url(#evaG)"/>
  <circle cx="212" cy="216" r="46" fill="#e0f2fe" fill-opacity="0.35"/>
  <text x="256" y="294" text-anchor="middle" font-family="system-ui,-apple-system,sans-serif" font-size="140" font-weight="800" fill="#f8fafc">E</text>
</svg>
"""



def _wall_call_health(value: object) -> str:
    return _appliance_engine().wall_health(value)


def _asset_not_modified(request: Request, etag: str) -> bool:
    return _appliance_engine().asset_not_modified(request.headers.getlist("if-none-match"), etag)


def create_appliance_wizard_app(
    service: ApplianceSetupPort, *, pocket_approval: PocketBrowserPort | None = None,
) -> FastAPI:
    """Create the FastAPI application for the 1-click Eva appliance & character wizard."""
    app = FastAPI(title="Eva Appliance Wizard", docs_url=None, redoc_url=None, openapi_url=None)
    install_runtime_source_route(app, __file__)
    def _client_host(request: Request) -> str | None:
        return request.client.host if request.client else None

    def _require_lan(request: Request) -> str:
        host = _client_host(request)
        if not service.client_permitted(host):
            raise HTTPException(
                status_code=403,
                detail="alleen toegankelijk vanaf dit apparaat of je eigen thuisnetwerk",
            )
        return host or "unknown"
    def _require_same_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        host_header = request.headers.get("host")
        if origin is not None and host_header and origin != f"{request.url.scheme}://{host_header}":
            raise HTTPException(status_code=403, detail="herkomst geweigerd")

    def _require_session(request: Request) -> None:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            raise HTTPException(status_code=401, detail="koppeling vereist")

    from eva.adapters.api.wall_school import install_wall_school
    school_page = install_wall_school(app, service, _require_session, _require_same_origin, _SESSION_COOKIE, _DASHBOARD_STATIC_DIR)
    async def _read_json(request: Request, *, max_bytes: int = 32_768) -> dict[str, Any]:
        raw = await request.body()
        if len(raw) > max_bytes:
            raise HTTPException(status_code=413, detail="invoer te groot")
        try:
            data = json.loads(raw.decode("utf-8") if raw else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="ongeldige JSON-invoer") from exc
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="JSON-object vereist")
        return data

    def _call(fn, *args, **kwargs) -> JSONResponse:
        try:
            payload = fn(*args, **kwargs)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if isinstance(status_code, int) and 400 <= status_code < 600:
                raise HTTPException(status_code=status_code, detail=str(exc)) from exc
            raise
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    async def _dispatch(fn, *args, **kwargs):
        try:
            payload = await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if isinstance(status_code, int) and 400 <= status_code < 600:
                raise HTTPException(status_code=status_code, detail=str(exc)) from exc
            raise
        return payload

    async def _acall(fn, *args, **kwargs) -> JSONResponse:
        return JSONResponse(await _dispatch(fn, *args, **kwargs), headers=_SECURITY_HEADERS)

    def owner_post(path: str, name: str, method: str, *, limit: int = 32_768,
                   origin: bool = False, param: str | None = None) -> None:
        """Register a fixed service operation. Only the argument comes from the URL."""
        async def handler(request: Request) -> JSONResponse:
            _require_session(request)
            _require_same_origin(request)
            args = [request.path_params[param]] if param else []
            if limit:
                args.append(await _read_json(request, max_bytes=limit))
            kwargs = {"base_origin": _request_origin(request)} if origin else {}
            return await _acall(getattr(service, method), *args, **kwargs)

        app.post(f"/internal/v1/appliance/{path}", name=name)(handler)

    @app.exception_handler(HTTPException)
    async def _error_handler(_request: Request, error: HTTPException) -> JSONResponse:
        return JSONResponse(
            {"detail": error.detail},
            status_code=error.status_code,
            headers=_SECURITY_HEADERS,
        )

    def _request_origin(request: Request) -> str:
        host = request.headers.get("host") or "127.0.0.1:8765"
        return f"{request.url.scheme}://{host}"

    @app.options("/internal/v1/appliance/ping")
    def options_ping(request: Request) -> Response:
        _require_lan(request)
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Cache-Control": "no-store",
            },
        )

    @app.get("/internal/v1/appliance/ping")
    def get_ping(request: Request) -> JSONResponse:
        _require_lan(request)
        return JSONResponse(
            service.public_ping(),
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/pair", response_class=HTMLResponse)
    def pair_page(request: Request) -> Response:
        _require_lan(request)
        if request.query_params.get("kiosk") == "1" and service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return RedirectResponse(url="/?kiosk=1#", status_code=303, headers=_SECURITY_HEADERS)
        return HTMLResponse((_DASHBOARD_STATIC_DIR / "wizard-pair.html").read_bytes(), headers=_SECURITY_HEADERS)

    @app.get("/", response_class=HTMLResponse)
    def root_page(request: Request) -> Response:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return HTMLResponse((_DASHBOARD_STATIC_DIR / "wizard-pair.html").read_bytes(), status_code=401, headers=_SECURITY_HEADERS)
        q = request.query_params
        wall = q.get("kiosk") == "1" and q.get("pocket") != "1" and service.wall_as_default_kiosk()
        if wall and q.get("embedded") != "1" and "EvaUnifiDisplay/" in request.headers.get("user-agent", ""):
            from urllib.parse import urlencode
            return RedirectResponse("/wand?" + urlencode({k: q[k] for k in ("kiosk", "bord") if k in q}), 303, _SECURITY_HEADERS)
        page = WALL_DASHBOARD_HTML if wall and q.get("stage") != "1" else IMMERSIVE_STAGE_HTML
        return HTMLResponse(school_page(request, page), headers=_STAGE_SECURITY_HEADERS)

    @app.get("/wand", response_class=HTMLResponse)
    def wall_dashboard_page(request: Request) -> HTMLResponse:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return HTMLResponse((_DASHBOARD_STATIC_DIR / "wizard-pair.html").read_bytes(), status_code=401, headers=_SECURITY_HEADERS)
        from eva.adapters.api.wall_media import android_page
        html = android_page(request, WALL_DASHBOARD_HTML, school_page(request, WALL_DASHBOARD_HTML), _DASHBOARD_STATIC_DIR)
        return HTMLResponse(html, headers=_STAGE_SECURITY_HEADERS)

    @app.get("/herstel", response_class=HTMLResponse)
    def recovery_page(request: Request) -> Response:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return RedirectResponse(url="/pair", status_code=302, headers=_SECURITY_HEADERS)
        return HTMLResponse(recovery_html(), headers=_SECURITY_HEADERS)

    @app.get("/beheer", response_class=HTMLResponse)
    def beheer_page(request: Request) -> HTMLResponse:
        _require_lan(request)
        if not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            return HTMLResponse((_DASHBOARD_STATIC_DIR / "wizard-pair.html").read_bytes(), status_code=401, headers=_SECURITY_HEADERS)
        return HTMLResponse((_DASHBOARD_STATIC_DIR / "wizard-home.html").read_bytes(), headers=_SECURITY_HEADERS)

    @app.get("/sw.js")
    def get_pocket_service_worker(request: Request) -> Response:
        _require_lan(request)
        return Response(
            content=(_DASHBOARD_STATIC_DIR / "wizard-pocket-sw.js").read_bytes(),
            media_type="application/javascript; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Service-Worker-Allowed": "/",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/internal/v1/appliance/pocket-icon.svg")
    def get_pocket_icon_svg(request: Request) -> Response:
        _require_lan(request)
        return Response(
            content=_POCKET_ICON_SVG,
            media_type="image/svg+xml; charset=utf-8",
            headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/appliance/pocket-manifest.json")
    def get_pocket_manifest(request: Request) -> JSONResponse:
        _require_lan(request)
        return JSONResponse(
            {
                "id": "/?pocket=1",
                "name": "Eva Pocket — Digitale Huisgenoot",
                "short_name": "Eva Pocket",
                "description": "Jouw eigen digitale huisgenoot op iPhone, Android en thuisnetwerk.",
                "start_url": "/?pocket=1",
                "scope": "/",
                "display": "standalone",
                "orientation": "portrait-primary",
                "background_color": "#050914",
                "theme_color": "#050914",
                "lang": "nl-NL",
                "icons": [
                    {
                        "src": "/internal/v1/appliance/pocket-icon.svg",
                        "sizes": "any",
                        "type": "image/svg+xml",
                        "purpose": "any maskable",
                    }
                ],
            },
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/appliance/push/status")
    async def get_web_push_status(request: Request) -> JSONResponse:
        _require_session(request)
        return await _acall(service.web_push_status)

    owner_post("push/subscribe", "post_web_push_subscribe", "subscribe_web_push")
    owner_post("push/unsubscribe", "post_web_push_unsubscribe", "unsubscribe_web_push")

    @app.post("/internal/v1/appliance/push/test")
    async def post_web_push_test(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw and raw.strip():
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        return await _acall(service.send_test_web_push, body)

    @app.get("/internal/v1/appliance/stage-assets/{asset_name}")
    def get_stage_asset(request: Request, asset_name: str) -> Response:
        _require_lan(request)
        has_owner = service.is_paired_session(request.cookies.get(_SESSION_COOKIE))
        has_welcome = request.cookies.get(_WELCOME_COOKIE) == "1"
        if not has_owner and not has_welcome:
            raise HTTPException(status_code=401, detail="koppeling vereist")
        media_type = _STAGE_ASSETS.get(asset_name)
        if media_type is None:
            raise HTTPException(status_code=404, detail="stage-bestand niet gevonden")
        asset_path = _CORTEX_STATIC_DIR / asset_name
        try:
            asset_stat = asset_path.stat()
        except (FileNotFoundError, NotADirectoryError):
            raise HTTPException(status_code=404, detail="stage-bestand niet beschikbaar") from None
        if not S_ISREG(asset_stat.st_mode):
            raise HTTPException(status_code=404, detail="stage-bestand niet beschikbaar")
        headers = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}
        response = FileResponse(asset_path, media_type=media_type, headers=headers, stat_result=asset_stat)
        etag = response.headers["etag"]
        if _asset_not_modified(request, etag):
            return Response(status_code=304, headers={**headers, "ETag": etag})
        return response

    @app.post("/internal/v1/appliance/pair-local")
    async def pair_local_loopback(request: Request) -> Response:
        client_key = _require_lan(request)
        _require_same_origin(request)
        host_hdr = (request.headers.get("host") or "").split(":", 1)[0].strip().lower()
        if host_hdr not in {"127.0.0.1", "localhost", "[::1]"}:
            raise HTTPException(status_code=403, detail="alleen rechtstreeks op deze pc toegestaan")
        try:
            session_id = service.exchange_loopback_session(remote_host=client_key)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 403)
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        response = Response(status_code=204, headers=_SECURITY_HEADERS)
        response.set_cookie(
            key=_SESSION_COOKIE,
            value=session_id,
            max_age=12 * 3600,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return response

    @app.get("/koppel", response_class=HTMLResponse)
    def koppel_page(request: Request) -> HTMLResponse:
        _require_lan(request)
        return HTMLResponse((_DASHBOARD_STATIC_DIR / "wizard-pair.html").read_bytes(), headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/koppel-code")
    async def redeem_koppel_code(request: Request) -> JSONResponse:
        client_key = _require_lan(request)
        _require_same_origin(request)
        body = await _read_json(request)
        code = str(body.get("code", ""))
        try:
            res = service.redeem_short_pair_code(code, client_key=client_key)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 401)
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        response = JSONResponse(
            {
                "ok": True,
                "redirect_path": res["redirect_path"],
                "label": res["label"],
            },
            headers=_SECURITY_HEADERS,
        )
        if res.get("session_id"):
            response.set_cookie(
                key=_SESSION_COOKIE,
                value=str(res["session_id"]),
                max_age=int(res.get("cookie_ttl_s") or 30 * 86400),
                httponly=True,
                samesite="strict",
                secure=request.url.scheme == "https",
                path="/",
            )
        return response

    @app.post("/internal/v1/appliance/pair")
    async def pair_exchange(request: Request) -> Response:
        client_key = _require_lan(request)
        _require_same_origin(request)
        body = await _read_json(request)
        code = str(body.get("code", ""))
        try:
            session_id = service.exchange_pairing_code(code, client_key=client_key)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 401)
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        response = Response(status_code=204, headers=_SECURITY_HEADERS)
        clean_code = code.strip()
        if clean_code.startswith("EVA-DISP-"):
            cookie_ttl = 365 * 86400
        elif clean_code.startswith("EVA-PKT-"):
            cookie_ttl = 30 * 86400
        else:
            cookie_ttl = 12 * 3600
        response.set_cookie(
            key=_SESSION_COOKIE,
            value=session_id,
            max_age=cookie_ttl,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return response

    @app.get("/internal/v1/appliance/status")
    def get_status(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.status_snapshot)

    owner_post("language", "post_language", "save_language_preference")
    owner_post("profile", "post_profile", "save_profile_and_hardware")
    owner_post("character/preview", "post_char_preview", "preview_character")
    owner_post("character", "post_character", "save_character")
    owner_post("character/rollback", "post_character_rollback", "rollback_character", limit=0)

    @app.get("/internal/v1/appliance/character/soul-export")
    def get_soul_export(request: Request) -> PlainTextResponse:
        _require_session(request)
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": 'attachment; filename="SOUL.md"',
        }
        return PlainTextResponse(service.export_soul_markdown(), headers=headers)

    owner_post("model/codex/start", "post_codex_start", "start_codex_login", limit=0)

    @app.get("/internal/v1/appliance/model/codex/status")
    def get_codex_status(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.poll_codex_login)

    owner_post("model/api", "post_model_api", "save_and_test_api_model")
    owner_post("model/budget", "post_model_budget", "save_model_budget")
    owner_post("modules/{module_id}", "post_module", "save_module", param="module_id")
    owner_post("modules/{module_id}/test", "post_module_test", "test_module", param="module_id")
    owner_post("apply", "post_apply", "apply_installation", limit=0)

    @app.get("/internal/v1/appliance/export")
    def get_export(request: Request) -> JSONResponse:
        _require_session(request)
        bundle = service.export_portable_bundle()
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": 'attachment; filename="eva-appliance-profiel.json"',
        }
        return JSONResponse(bundle, headers=headers)

    @app.post("/internal/v1/appliance/import")
    async def post_import(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        raw = await request.body()
        if len(raw) > 262_144:
            raise HTTPException(status_code=413, detail="profielbestand te groot")
        try:
            payload = json.loads(raw.decode("utf-8") if raw else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="ongeldige JSON in profielbestand") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="profielbestand moet een JSON-object zijn")
        return await _acall(service.import_portable_bundle, payload)

    @app.get("/internal/v1/appliance/contact")
    def get_contact_hub(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.contact_hub_snapshot, base_origin=_request_origin(request))

    owner_post("contact/device", "post_contact_device", "create_device_pairing", origin=True)
    owner_post("contact/device/{grant_id}/revoke", "post_contact_device_revoke", "revoke_device_pairing", limit=0, param="grant_id")
    owner_post("contact/telegram/start", "post_contact_tg_start", "start_telegram_magic_link")

    @app.get("/internal/v1/appliance/contact/telegram/status")
    def get_contact_tg_status(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.poll_telegram_magic_link)

    @app.post("/internal/v1/appliance/contact/telegram/{telegram_user_id}/remove")
    async def post_contact_tg_remove(request: Request, telegram_user_id: int) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.remove_telegram_contact, telegram_user_id)

    owner_post("contact/test", "post_contact_test", "test_live_contact")

    @app.get("/internal/v1/appliance/living/state")
    def get_living_state(request: Request) -> JSONResponse:
        _require_session(request)
        return _call(service.living_stage_snapshot, base_origin=_request_origin(request))

    owner_post("living/turn", "post_living_turn", "handle_living_turn", limit=524_288, origin=True)
    owner_post("living/undo/{change_id}", "post_living_undo", "undo_living_change", limit=0, param="change_id")

    @app.post("/internal/v1/appliance/living/rules/{rule_index}/remove")
    async def post_living_remove_rule(request: Request, rule_index: int) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        return await _acall(service.remove_household_rule, rule_index)

    @app.post("/internal/v1/appliance/living/guest-mode")
    async def post_living_guest_mode(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(service.set_guest_mode, enabled=bool(body.get("enabled", False)))

    owner_post("living/lan-scan", "post_living_lan_scan", "scan_lan_devices", limit=0)

    @app.post("/internal/v1/appliance/living/lan-device/{device_id}")
    async def post_living_lan_device(request: Request, device_id: str) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        return await _acall(
            service.set_lan_device_consent,
            device_id,
            approved=bool(body.get("approved", True)),
        )

    owner_post("living/member-welcome", "post_living_member_welcome", "create_member_welcome", origin=True)

    @app.post("/internal/v1/appliance/living/speech")
    async def post_living_speech(request: Request) -> Response:
        _require_lan(request)
        has_owner = service.is_paired_session(request.cookies.get(_SESSION_COOKIE))
        has_welcome = request.cookies.get(_WELCOME_COOKIE) == "1"
        if not has_owner and not has_welcome:
            raise HTTPException(status_code=401, detail="koppeling vereist")
        _require_same_origin(request)
        body = await _read_json(request)
        # Old servers ignore wall_part. A stale display can never spend on a prefetch.
        if "wall_part" in body:
            synth = await asyncio.to_thread(service.synthesize_living_speech, str(body["wall_part"]), unpaid_only=True)
        else:
            synth = await asyncio.to_thread(service.synthesize_living_speech, str(body.get("text", "")))
        if synth is None:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        audio_bytes, media_type = synth
        return Response(
            content=audio_bytes,
            media_type=media_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    def _service_mp_dir() -> Any:
        fn: Any = getattr(service, "_model_providers_dir", None)
        return fn() if callable(fn) else None

    @app.get("/internal/v1/appliance/doorbell-tts/{clip_token}")
    async def get_doorbell_tts_clip(request: Request, clip_token: str) -> Response:
        _require_lan(request)
        from eva.operations.doorbell_reflex import read_doorbell_tts_clip

        hit = await asyncio.to_thread(read_doorbell_tts_clip, clip_token, mp_dir=_service_mp_dir())
        if hit is None:
            raise HTTPException(status_code=404, detail="clip verlopen of onbekend")
        audio_bytes, media_type = hit
        return Response(
            content=audio_bytes,
            media_type=media_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/appliance/people/face-status")
    async def get_people_face_status(request: Request) -> JSONResponse:
        _require_session(request)
        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore

        summary = await asyncio.to_thread(
            lambda: LocalFaceEnrollmentStore(_service_mp_dir()).status_summary()
        )
        return JSONResponse(summary, headers={"Cache-Control": "no-store"})

    @app.post("/internal/v1/appliance/people/face-enroll")
    async def post_people_face_enroll(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        import base64 as _b64
        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore

        body = await _read_json(request, max_bytes=8_388_608)
        person = str(body.get("person") or body.get("member_id") or "").strip()
        role = str(body.get("role") or "bekende").strip()
        raw_b64 = str(body.get("image_b64") or "").strip()
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            img_bytes = _b64.b64decode(raw_b64, validate=False) if raw_b64 else b""
            res = await asyncio.to_thread(
                lambda: LocalFaceEnrollmentStore(_service_mp_dir()).enroll_photo(
                    person_or_member_id=person, image_bytes=img_bytes, default_role=role
                )
            )
            return JSONResponse(res, headers={"Cache-Control": "no-store"})
        except (ValueError, PermissionError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/internal/v1/appliance/people/face-delete")
    async def post_people_face_delete(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore

        body = await _read_json(request)
        person = str(body.get("person") or body.get("member_id") or "").strip()
        removed = await asyncio.to_thread(
            lambda: LocalFaceEnrollmentStore(_service_mp_dir()).delete_person_faces(person)
        )
        return JSONResponse({"ok": True, "removed": removed}, headers={"Cache-Control": "no-store"})

    owner_post("living/voice-enroll", "post_living_voice_enroll", "enroll_living_voice", limit=524_288)
    owner_post("living/voice-check", "post_living_voice_check", "check_living_voice", limit=524_288)
    owner_post("living/wizard-state", "post_living_wizard_state", "set_onboarding_wizard_state")

    @app.post("/internal/v1/appliance/living/smart-home/connect")
    async def post_living_smart_home_connect(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        payload = await _read_json(request)
        if "family_calendar_entity" in payload and (
            request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or request.client is None or request.client.host not in {"127.0.0.1", "::1"}
            or not request.headers.get("origin")
        ):
            raise HTTPException(status_code=403, detail="Kies de gezinsagenda via Eva op deze pc (localhost).")
        return await _acall(service.connect_smart_home, payload)

    owner_post("living/modules/{module_id}/toggle", "post_living_module_toggle", "toggle_stage_module", origin=True, param="module_id")
    owner_post("living/ha-voice/connect", "post_living_ha_voice_connect", "connect_ha_hey_eva", origin=True)

    @app.get("/internal/v1/appliance/update/status")
    async def get_appliance_update_status(request: Request) -> JSONResponse:
        _require_session(request)
        return await _acall(service.check_appliance_update)

    @app.post("/internal/v1/appliance/update/apply")
    async def post_appliance_update_apply(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        force = False
        try:
            raw_body = await request.body()
            if raw_body and raw_body.strip():
                parsed_body = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed_body, Mapping):
                    force = bool(parsed_body.get("force"))
        except Exception:
            force = False
        try:
            return await _acall(service.apply_appliance_update, force=force)
        except TypeError:
            return await _acall(service.apply_appliance_update)

    @app.get("/internal/v1/appliance/static/{asset_name}")
    def get_dashboard_static_asset(asset_name: str, request: Request) -> Response:
        _require_lan(request)
        if asset_name not in _ALLOWED_DASHBOARD_STATIC:
            raise HTTPException(status_code=404, detail="asset niet gevonden")
        asset_path = _DASHBOARD_STATIC_DIR / asset_name
        if not asset_path.is_file():
            raise HTTPException(status_code=404, detail="asset ontbreekt")
        content = asset_path.read_bytes()
        etag = f'"{hashlib.sha256(content).hexdigest()}"'
        headers = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff", "ETag": etag}
        if _asset_not_modified(request, etag):
            return Response(status_code=304, headers=headers)
        media_type = {
            ".wasm": "application/wasm",
            ".bin": "application/octet-stream",
        }.get(asset_path.suffix, "application/javascript; charset=utf-8")
        return Response(content, media_type=media_type, headers=headers)

    @app.get("/internal/v1/appliance/reality-check")
    def get_appliance_reality_check(request: Request) -> JSONResponse:
        _require_session(request)
        rt_root = getattr(service, "runtime_root", None)
        p = (Path(rt_root) if rt_root is not None else runtime_data_dir()) / "work" / "model-providers" / "live-reality-check.json"
        if p.is_file() and not p.is_symlink():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return JSONResponse(data, headers={"Cache-Control": "no-store"})
            except (OSError, ValueError):
                pass
        return JSONResponse(
            {"contract": "EvaLiveRealityCheck/v1", "available": False, "gates": {}},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/internal/v1/appliance/services/restart")
    async def post_appliance_services_restart(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        force = False
        try:
            raw_body = await request.body()
            if raw_body and raw_body.strip():
                parsed_body = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed_body, Mapping):
                    force = bool(parsed_body.get("force"))
        except Exception:
            force = False
        try:
            return await _acall(service.restart_appliance_services, force=force)
        except TypeError:
            return await _acall(service.restart_appliance_services)

    @app.get("/internal/v1/appliance/ha-voice/eva2_voice.zip")
    def get_eva2_voice_zip(request: Request) -> Response:
        _require_session(request)
        try:
            zip_bytes = service.build_eva2_voice_component_zip()
        except Exception as exc:
            status_code = getattr(exc, "status_code", 500)
            raise HTTPException(status_code=int(status_code), detail=str(exc)) from exc
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                **_SECURITY_HEADERS,
                "Content-Disposition": 'attachment; filename="eva2_voice_home_assistant.zip"',
            },
        )

    @app.post("/internal/v1/appliance/loopback/module-action")
    async def post_loopback_module_action(request: Request) -> JSONResponse:
        host = request.client.host if request.client else ""
        if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
            raise HTTPException(status_code=403, detail="alleen lokaal toegestaan")
        body = await _read_json(request)
        return await _acall(
            service.handle_loopback_module_action,
            body,
            auth_header=request.headers.get("authorization"),
        )

    @app.api_route(
        "/internal/v1/ha-voice/{subpath:path}",
        methods=["GET", "POST"],
    )
    async def proxy_ha_voice(request: Request, subpath: str) -> Response:
        _require_lan(request)
        raw = await request.body()
        if len(raw) > 262_144:
            raise HTTPException(status_code=413, detail="invoer te groot")
        try:
            status_code, resp_headers, body_or_iter = await asyncio.to_thread(
                service.open_ha_voice_stream,
                method=request.method,
                subpath=subpath,
                query=request.url.query,
                headers=dict(request.headers),
                body=raw,
            )
        except Exception as exc:
            err_status = getattr(exc, "status_code", None)
            if isinstance(err_status, int) and 400 <= err_status < 600:
                raise HTTPException(status_code=err_status, detail=str(exc)) from exc
            raise
        if isinstance(body_or_iter, (bytes, bytearray)):
            return Response(content=bytes(body_or_iter), status_code=status_code, headers=resp_headers)
        return StreamingResponse(body_or_iter, status_code=status_code, headers=resp_headers)

    owner_post("living/integrations/connect", "post_living_integrations_connect", "connect_universal_service")

    @app.post("/internal/v1/appliance/living/vault-import")
    async def post_living_vault_import(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=2 * 1024 * 1024 + 65_536)
        return await _acall(getattr(service, "import_password_vault"), body)

    def _check_service_guest_unlocked() -> None:
        load_st = getattr(service, "_load_state", None)
        st = load_st() if callable(load_st) else None
        if isinstance(st, Mapping) and bool(st.get("guest_mode_active", False)):
            raise HTTPException(status_code=403, detail="vergrendeld tijdens gast-/visitemodus")

    @app.get("/internal/v1/appliance/living/ha-flows")
    async def get_living_ha_flows(request: Request) -> JSONResponse:
        _require_session(request)
        _check_service_guest_unlocked()
        from eva.operations.ha_headless_pairing import HeadlessHaPairingService

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        return await _acall(HeadlessHaPairingService(rt_root).discover_flows)

    @app.post("/internal/v1/appliance/living/ha-flows/pair")
    async def post_living_ha_flows_pair(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        _check_service_guest_unlocked()
        from eva.operations.ha_headless_pairing import HeadlessHaPairingService

        body = await _read_json(request)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        raw_ui = body.get("user_input")
        try:
            res = await asyncio.to_thread(
                HeadlessHaPairingService(rt_root).start_or_advance_pairing,
                str(body.get("target") or body.get("handler") or ""),
                flow_id=str(body.get("flow_id") or ""),
                user_input=dict(raw_ui) if isinstance(raw_ui, Mapping) else None,
                goal_nl=str(body.get("goal_nl") or ""),
            )
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=403 if isinstance(exc, PermissionError) else 400, detail=str(exc)) from exc
        return JSONResponse(res, headers=_SECURITY_HEADERS)

    @app.get("/kluis-invullen/{token}", response_class=HTMLResponse)
    def get_vault_fill_page(request: Request, token: str) -> HTMLResponse:  # noqa: ARG001
        _require_lan(request)
        from eva.operations.vault_fill_link import VAULT_FILL_PAGE_HTML

        return HTMLResponse(
            VAULT_FILL_PAGE_HTML,
            headers={**_SECURITY_HEADERS, "Referrer-Policy": "no-referrer"},
        )

    @app.get("/internal/v1/appliance/vault-fill/{token}")
    def get_vault_fill_pending(request: Request, token: str) -> JSONResponse:
        _require_lan(request)
        _check_service_guest_unlocked()
        from eva.operations.vault_fill_link import verify_pending_vault_fill_token

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        try:
            pub = verify_pending_vault_fill_token(rt_root, token)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "pending": pub}, headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/vault-fill/{token}")
    async def post_vault_fill_submit(request: Request, token: str) -> JSONResponse:
        _require_lan(request)
        _require_same_origin(request)
        _check_service_guest_unlocked()
        from eva.operations.vault_fill_link import verify_pending_vault_fill_token

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        try:
            pending = verify_pending_vault_fill_token(rt_root, token)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        body = await _read_json(request)
        p_kind = str(pending.get("service_kind") or "rest_api")
        if p_kind == "ha_config_flow":
            raw_fi = body.get("flow_input")
            pinned: dict[str, Any] = {
                "service_id": str(pending["service_id"]),
                "title": str(pending.get("title") or pending["service_id"]),
                "service_kind": "ha_config_flow",
                "auth_mode": "ha_flow",
                "ha_flow_id": str(pending.get("ha_flow_id") or ""),
                "flow_input": dict(raw_fi) if isinstance(raw_fi, Mapping) else {},
                "auto_resume_turn": True,
            }
        else:
            raw_url = str(body.get("base_url") or pending.get("default_url") or "").strip()
            low_u = raw_url.lower()
            if p_kind not in {"smb", "samba"} and (low_u.startswith(("smb://", "cifs://")) or raw_url.startswith("\\\\")):
                raise HTTPException(status_code=400, detail="protocol komt niet overeen met het koppelverzoek")
            if p_kind not in {"ssh", "sftp"} and low_u.startswith(("ssh://", "sftp://")):
                raise HTTPException(status_code=400, detail="protocol komt niet overeen met het koppelverzoek")
            pinned = {
                "service_id": str(pending["service_id"]),
                "title": str(pending.get("title") or pending["service_id"]),
                "service_kind": p_kind,
                "auth_mode": str(pending.get("auth_mode") or "api_key"),
                "base_url": raw_url,
                "request_id": pending.get("request_id"),
                "username": str(body.get("username") or ""),
                "secret": str(body.get("secret") or ""),
                "smtp_url": str(body.get("smtp_url") or ""),
                "also_connect_unifi_pair": False,
                "skip_probe": False,
                "auto_resume_turn": True,
            }
        return await _acall(service.connect_universal_service, pinned)

    owner_post("living/integrations/{service_id}/remove", "post_living_integrations_remove", "remove_universal_service", limit=0, param="service_id")
    owner_post("living/capabilities/{capability_id}/remove", "post_living_capability_remove", "delete_custom_capability", limit=0, param="capability_id")
    owner_post("living/knowledge-bank", "post_living_knowledge_bank_save", "save_knowledge_bank_entry", limit=65_536)
    owner_post("living/knowledge-bank/{item_id}/remove", "post_living_knowledge_bank_remove", "delete_knowledge_bank_entry", limit=0, param="item_id")

    @app.get("/internal/v1/appliance/lan-ca.crt", response_class=PlainTextResponse)
    def get_lan_ca_certificate(request: Request) -> Response:
        _require_lan(request)
        pem = service.get_lan_ca_cert_pem()
        return Response(
            content=pem.encode("utf-8"),
            media_type="application/x-x509-ca-cert",
            headers={
                "Content-Disposition": 'attachment; filename="eva-thuis-ca.crt"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    owner_post("living/main-display", "post_living_main_display", "save_main_display_config", origin=True)
    owner_post("living/main-display/wake", "post_living_main_display_wake", "wake_main_display", limit=0)

    @app.get("/internal/v1/appliance/wall-dashboard/snapshot")
    async def get_wall_dashboard_snapshot(request: Request) -> JSONResponse:
        _require_session(request)
        notice_local_wake(request)
        bord = request.query_params.get("bord")
        args = {"board_slug": bord} if bord else {}
        if day := request.query_params.get("from"):
            from datetime import date
            try:
                anchor = date.fromisoformat(day)
                if anchor.isoformat() != day or abs((anchor - date.today()).days) > 1830:
                    raise ValueError
            except ValueError:
                raise HTTPException(status_code=400, detail="Ongeldige agendadatum") from None
            args["calendar_from"] = day
        return await _acall(service.wall_dashboard_snapshot, **args)

    @app.get("/internal/v1/appliance/wall-dashboard/live-data")
    async def get_wall_dashboard_live_data(request: Request) -> JSONResponse:
        _require_lan(request)
        from eva.operations.wall_dashboard_boards import verify_live_data_token

        origin = request.headers.get("origin")
        host_hdr = request.headers.get("host")
        same_orig = f"{request.url.scheme}://{host_hdr}" if host_hdr else ""
        if origin is not None and origin not in {"null", same_orig}:
            raise HTTPException(status_code=403, detail="externe herkomst geweigerd")
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        mp_dir = rt_root / "work" / "model-providers"
        tok_ok = verify_live_data_token(mp_dir, request.query_params.get("token"))
        if not tok_ok and not service.is_paired_session(request.cookies.get(_SESSION_COOKIE)):
            raise HTTPException(status_code=401, detail="koppeling of live-token vereist")
        bord = request.query_params.get("bord")
        snap = await asyncio.to_thread(service.wall_dashboard_snapshot, **({"board_slug": bord} if bord else {}))
        safe_feed = {
            "contract": "EvaWallLiveFeed/v1",
            "active_board": snap.get("active_board"),
            "today": snap.get("today"),
            "server_time": snap.get("server_time"),
            "weather": snap.get("weather"),
            "home_assistant": snap.get("home_assistant"),
            "events": (snap.get("events") or [])[:16],
            "boards": snap.get("boards", []),
        }
        hdrs = dict(_SECURITY_HEADERS)
        if tok_ok and origin == "null":
            hdrs["Access-Control-Allow-Origin"] = "null"
            hdrs["Vary"] = "Origin"
        return JSONResponse(safe_feed, headers=hdrs)

    @app.get("/internal/v1/appliance/wall-dashboard/media-art")
    async def get_wall_dashboard_media_art(request: Request) -> Response:
        _require_session(request)
        from eva.operations.wall_dashboard_boards import fetch_ha_media_artwork

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        art = await asyncio.to_thread(fetch_ha_media_artwork, rt_root, request.query_params.get("entity_id") or "")
        if art is None:
            raise HTTPException(status_code=404, detail="geen albumhoes beschikbaar")
        art_hdrs = {
            **_SECURITY_HEADERS,
            "Cache-Control": "private, max-age=30",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
        return Response(content=art[0], media_type=art[1], headers=art_hdrs)

    @app.post("/internal/v1/appliance/wall-dashboard/media-control")
    async def post_wall_dashboard_media_control(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.operations.wall_dashboard_boards import control_ha_media_player

        body = await _read_json(request)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        try:
            await asyncio.to_thread(control_ha_media_player, rt_root, entity_id=str(body.get("entity_id") or ""), action=str(body.get("action") or "play_pause"))
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        bord = str(body.get("board") or "").strip()
        snap = await asyncio.to_thread(service.wall_dashboard_snapshot, **({"board_slug": bord} if bord else {}))
        return JSONResponse({"ok": True, "snapshot": snap}, headers=_SECURITY_HEADERS)

    owner_post("wall-dashboard/config", "post_wall_dashboard_config", "update_wall_dashboard_config")

    @app.post("/internal/v1/appliance/wall-dashboard/render")
    async def post_wall_render(request: Request) -> JSONResponse:
        from eva.operations.widget_presentation import report

        _require_session(request)
        _require_same_origin(request)
        return await _acall(report, service, await _read_json(request))

    owner_post("wall-dashboard/events", "post_wall_dashboard_events", "mutate_wall_dashboard_event")
    owner_post("wall-dashboard/ha-toggle", "post_wall_dashboard_ha_toggle", "toggle_wall_ha_entity")

    from eva.adapters.api.wall_media import checked_stream, install_wall_media, visible_overlay
    @app.get("/internal/v1/appliance/wall-dashboard/overlay")
    async def get_wall_dashboard_overlay(request: Request) -> JSONResponse:
        _require_session(request)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        ov = await asyncio.to_thread(visible_overlay, rt_root, service, _require_session, request)
        return JSONResponse({"ok": True, "overlay": ov}, headers={**_SECURITY_HEADERS, "Cache-Control": "no-store"})

    overlay_sse_active = 0
    overlay_sse_max = 16

    @app.get("/internal/v1/appliance/wall-dashboard/overlay/events")
    async def stream_wall_dashboard_overlay_events(request: Request) -> StreamingResponse:
        nonlocal overlay_sse_active
        _require_session(request)
        if overlay_sse_active >= overlay_sse_max:
            raise HTTPException(status_code=503, detail="Maximaal aantal gelijktijdige overlay-streams bereikt")
        overlay_sse_active += 1
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())

        async def _sse():
            nonlocal overlay_sse_active
            last_sig = "__init__"
            idle_ticks = 0
            max_ticks = 50  # ~20s bounded lifetime so EventSource reconnects cleanly & never blocks shutdown
            try:
                yield b"retry: 1000\n\n"
                for _ in range(max_ticks):
                    if await request.is_disconnected():
                        break
                    ov = await asyncio.to_thread(visible_overlay, rt_root, service, _require_session, request)
                    sig = f"{ov.get('overlay_id')}:{ov.get('kind')}" if isinstance(ov, dict) else "none"
                    if sig != last_sig:
                        last_sig = sig
                        idle_ticks = 0
                        payload = json.dumps({"overlay": ov}, ensure_ascii=False, separators=(",", ":"))
                        yield f"event: overlay\ndata: {payload}\n\n".encode("utf-8")
                    else:
                        idle_ticks += 1
                        if idle_ticks >= 30:
                            idle_ticks = 0
                            yield b": keepalive\n\n"
                    await asyncio.sleep(0.4)
            except asyncio.CancelledError:
                return
            finally:
                overlay_sse_active = max(0, overlay_sse_active - 1)

        sse_hdrs = {
            **_SECURITY_HEADERS,
            "Cache-Control": "no-store, no-cache",
            "X-Accel-Buffering": "no",
        }
        return StreamingResponse(_sse(), media_type="text/event-stream", headers=sse_hdrs)

    @app.post("/internal/v1/appliance/wall-dashboard/overlay/dismiss")
    async def post_wall_dashboard_overlay_dismiss(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.operations.wall_overlay import dismiss_wall_overlay

        body = await _read_json(request, max_bytes=4096)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        try:
            res = await asyncio.to_thread(dismiss_wall_overlay, rt_root, overlay_id=str(body.get("overlay_id") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(res, headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/wall-dashboard/proactive/action")
    async def post_wall_dashboard_proactive_action(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.bootstrap.calm_escalation_runtime import (
            handle_wall_proactive_action_cross_process,
        )

        body = await _read_json(request, max_bytes=4096)
        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        mp_fn = getattr(service, "_model_providers_dir", None)
        mp_dir = Path(str(mp_fn())) if callable(mp_fn) else (rt_root / "work" / "model-providers")
        res = await asyncio.to_thread(
            handle_wall_proactive_action_cross_process,
            runtime_root=rt_root,
            mp_dir=mp_dir,
            notification_id=str(body.get("notification_id") or ""),
            action=str(body.get("action") or ""),
        )
        return JSONResponse(res, status_code=200 if res.get("ok") else 400, headers=_SECURITY_HEADERS)

    camera = install_wall_media(app, service, _require_session, _require_same_origin, _read_json, runtime_data_dir)

    @app.get("/internal/v1/appliance/wall-dashboard/camera-stream")
    async def get_wall_dashboard_camera_stream(request: Request) -> StreamingResponse:
        _require_session(request)
        from eva.operations.wall_overlay import open_ha_camera_mjpeg_stream
        root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        key = request.query_params.get("ovl")
        entity = await asyncio.to_thread(camera, root, service, key, request)
        if entity != request.query_params.get("entity_id"):
            raise HTTPException(403)
        try:
            mime, chunks = await open_ha_camera_mjpeg_stream(root, entity_id=entity)
        except (RuntimeError, ValueError, OSError):
            raise HTTPException(503, detail="Camera niet beschikbaar") from None
        return StreamingResponse(checked_stream(chunks, root, service, key, _require_session, request), media_type=mime,
                                 headers={**_SECURITY_HEADERS, "X-Accel-Buffering": "no"})

    @app.post("/internal/v1/appliance/living/vision-look")
    async def post_living_vision_look(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=4 * 1024 * 1024)
        return await _acall(service.handle_vision_look, body)

    @app.post("/internal/v1/appliance/living/memory-sync")
    async def post_living_memory_sync(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        await _read_json(request, max_bytes=16_384)
        if session_id := request.headers.get("X-Eva-End-Speaker-Turn"):
            from eva.operations.voice_speaker_routing import finish_speaker_turn
            finish_speaker_turn(service, session_id, input_id=request.headers.get("X-Eva-End-Speaker-Input"))
        return await _acall(service.record_stage_activity)

    owner_post("living/realtime/config", "post_living_realtime_config", "save_realtime_voice_preference")

    async def _pocket_question(request: Request, *, begin: bool) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        if request.url.scheme != "https":
            raise HTTPException(status_code=403, detail="Pocket-bevestiging vereist HTTPS")
        # No body, query parameter, or device ID is authority. Require an
        # explicit same-origin Origin header for the state-changing request.
        if begin:
            if not request.headers.get("origin") or not request.headers.get("host"):
                raise HTTPException(status_code=403, detail="herkomst geweigerd")
            if await _read_json(request, max_bytes=1024):
                raise HTTPException(status_code=400, detail="Geen Pocket-invoer verwacht")
        if pocket_approval is None:
            return JSONResponse({"state": "unavailable"}, status_code=503, headers=_SECURITY_HEADERS)
        try:
            action = pocket_approval.begin if begin else pocket_approval.status
            payload = await asyncio.to_thread(action, request.cookies.get(_SESSION_COOKIE))
        except PocketBrowserRejected as error:
            return JSONResponse({"state": error.state}, status_code=error.status_code, headers=_SECURITY_HEADERS)
        return JSONResponse(payload, status_code=201 if begin else 200, headers=_SECURITY_HEADERS)

    @app.get("/internal/v1/appliance/pocket/private")
    async def get_pocket_private(request: Request) -> JSONResponse:
        return await _pocket_question(request, begin=False)

    @app.post("/internal/v1/appliance/pocket/private")
    async def post_pocket_private(request: Request) -> JSONResponse:
        return await _pocket_question(request, begin=True)

    @app.post("/internal/v1/appliance/living/realtime/core/webrtc")
    @app.post("/internal/v1/appliance/living/realtime/webrtc")
    async def post_living_realtime_webrtc(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=262_144)
        pocket_cookie = (
            request.cookies.get(_SESSION_COOKIE)
            if pocket_approval is not None and request.url.scheme == "https"
            and request.headers.get("origin") and request.headers.get("host") else None
        )
        if not request.url.path.endswith("/core/webrtc") and body.get("core_voice") != 1:
            raise HTTPException(status_code=409, detail="Vernieuw het scherm voor de verbinding met Eva.")
        body["core_voice"] = 1
        result = await _acall(
            service.start_realtime_webrtc_session,
            body,
            base_origin=_request_origin(request),
            **({"private_pocket_cookie": pocket_cookie} if pocket_cookie else {}),
        )

        media = json.loads(bytes(result.body))
        expected = "input" if body.get("for_live_call") else "render" if body.get("media") == "render" else "script"
        if (media.get("media") != expected or not media.get("session_id")
                or (expected == "input" and not media.get("turn_token"))):
            raise HTTPException(status_code=409, detail="Deze spraaksessie heeft geen verbinding met Eva.")
        return result

    @app.post("/internal/v1/appliance/living/realtime/prepare-audio")
    async def post_living_realtime_preview_audio(request: Request) -> JSONResponse:
        from eva.operations.voice_core_session import prepare_voice_audio
        _require_session(request)
        _require_same_origin(request)
        return await _acall(prepare_voice_audio, service, await _read_json(request, max_bytes=174_080))

    @app.post("/internal/v1/appliance/living/realtime/prepare")
    async def post_living_realtime_prepare(request: Request) -> JSONResponse:
        from eva.operations.voice_core_session import prepare_voice_turn
        _require_session(request)
        _require_same_origin(request)
        return await _acall(prepare_voice_turn, service, await _read_json(request))

    @app.post("/internal/v1/appliance/living/realtime/turn")
    async def post_living_realtime_turn(request: Request) -> Response:
        from eva.adapters.api.wall_media import submit_wall_turn
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        if "speech_for" not in body:
            return await _acall(submit_wall_turn, service, body, request, _require_session)
        from eva.operations.display_speech import speak
        def permitted():
            return service.is_paired_session(request.cookies.get(_SESSION_COOKIE))
        result = await _dispatch(speak, service, body, permitted=permitted)
        if isinstance(result, StreamingResponse):
            return result
        return JSONResponse(result, headers=_SECURITY_HEADERS)

    @app.post("/internal/v1/appliance/living/realtime/stop")
    async def post_living_realtime_stop(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request)
        health = _wall_call_health(body.pop("wall_health", None))
        result = await _acall(service.stop_realtime_voice_session, body)
        if health:
            print(f"Eva wall call closed {health}", flush=True)
        return result

    install_wall_wake(app, service, _require_session, _require_same_origin, _read_json, _acall)

    owner_post("living/stt", "post_living_stt", "transcribe_speech_audio", limit=900_000)
    owner_post("living/proactive/poll", "post_living_proactive_poll", "poll_proactive_stage_messages")
    owner_post("living/spatial-cards/{card_id}/toggle", "post_living_spatial_card_toggle", "toggle_stage_spatial_card_item", origin=True, param="card_id")
    owner_post("living/spatial-cards/{card_id}/dismiss", "post_living_spatial_card_dismiss", "dismiss_stage_spatial_card", limit=0, origin=True, param="card_id")
    owner_post("living/family-board", "post_living_family_board", "mutate_stage_family_board", origin=True)
    owner_post("living/jarvis-action/{action_id}", "post_living_jarvis_action", "decide_stage_jarvis_action", origin=True, param="action_id")

    @app.get("/creaties/{slug}")
    async def get_living_creation_artifact(request: Request, slug: str) -> Response:
        _require_session(request)
        want_dl = request.query_params.get("download") == "1"
        serve_fn = getattr(service, "serve_creation_artifact")
        try:
            try:
                raw_bytes, media_type, filename = await asyncio.to_thread(
                    serve_fn, slug, inject_live_token=not want_dl
                )
            except TypeError:
                raw_bytes, media_type, filename = await asyncio.to_thread(serve_fn, slug)
        except Exception as exc:
            st_code = getattr(exc, "status_code", 404)
            raise HTTPException(status_code=int(st_code), detail=str(exc)) from exc
        force_dl = want_dl or media_type.startswith(("text/csv", "text/x-python"))
        hdrs: dict[str, str] = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if force_dl:
            safe_fn = re.sub(r'[^A-Za-z0-9._-]+', '_', filename) or "eva-creatie"
            hdrs["Content-Disposition"] = f'attachment; filename="{safe_fn}"'
        elif media_type.startswith("text/html"):
            hdrs["Content-Security-Policy"] = (
                "sandbox allow-scripts allow-forms allow-downloads; "
                "default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "img-src 'self' data: blob:; font-src data:; frame-ancestors 'self';"
            )
        return Response(content=raw_bytes, media_type=media_type, headers=hdrs)

    owner_post("living/creations/{slug}/dismiss", "post_living_creation_dismiss", "dismiss_stage_creation", limit=0, origin=True, param="slug")

    @app.get("/internal/v1/appliance/living/browser-shot")
    async def get_living_browser_screenshot(request: Request) -> Response:
        _require_session(request)
        try:
            jpg_bytes = await asyncio.to_thread(service.read_stage_browser_screenshot)
        except Exception as exc:
            st_code = getattr(exc, "status_code", 404)
            raise HTTPException(status_code=int(st_code), detail=str(exc)) from exc
        return Response(
            content=jpg_bytes,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    owner_post("living/autonomy/pulse", "post_living_autonomy_pulse", "run_autonomous_mind_cycle", limit=16_384, origin=True)
    owner_post("living/tasks/clear", "post_living_tasks_clear", "clear_stage_tasks", limit=0, origin=True)
    owner_post("living/fast-action", "post_living_fast_action", "execute_fast_action", limit=65_536, origin=True)

    @app.get("/internal/v1/appliance/living/sleep-consolidation")
    def get_living_sleep_consolidation(request: Request) -> JSONResponse:
        _require_session(request)
        from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        return _call(SleepTimeConsolidator(rt_root).status)

    @app.post("/internal/v1/appliance/living/sleep-consolidation/run")
    async def post_living_sleep_consolidation_run(request: Request) -> JSONResponse:
        _require_session(request)
        _require_same_origin(request)
        from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

        rt_root = Path(getattr(service, "runtime_root", None) or runtime_data_dir())
        return await _acall(SleepTimeConsolidator(rt_root).run_consolidation, manual=True)

    @app.post("/internal/v1/appliance/living/turn-stream")
    async def post_living_turn_stream(request: Request) -> StreamingResponse:
        _require_session(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=524_288)
        stream = service.stream_living_turn_ndjson(body, base_origin=_request_origin(request))
        return StreamingResponse(
            stream,
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/welkom/{token}", response_class=HTMLResponse)
    def get_member_welcome_page(request: Request, token: str) -> HTMLResponse:
        _require_lan(request)
        try:
            service.get_member_welcome(token)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 404)
            msg = str(exc) if isinstance(status_code, int) else "Deze welkomstlink is niet geldig."
            err_html = (
                "<!doctype html><html lang='nl'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Eva · Welkom</title></head>"
                "<body style='background:#050914;color:#f8fafc;font-family:system-ui,sans-serif;"
                "display:grid;place-items:center;min-height:100vh;margin:0;padding:24px;text-align:center'>"
                f"<div><h2>Uitnodiging niet geldig</h2><p style='color:#94a3b8'>{html.escape(msg)}</p></div></body></html>"
            )
            return HTMLResponse(err_html, status_code=int(status_code), headers=_STAGE_SECURITY_HEADERS)
        resp = HTMLResponse(MEMBER_WELCOME_HTML, headers=_STAGE_SECURITY_HEADERS)
        resp.set_cookie(
            key=_WELCOME_COOKIE,
            value="1",
            max_age=3600,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return resp

    @app.get("/internal/v1/appliance/welcome/{token}")
    def get_member_welcome_api(request: Request, token: str) -> JSONResponse:
        _require_lan(request)
        return _call(service.get_member_welcome, token)

    @app.post("/internal/v1/appliance/welcome/{token}/complete")
    async def post_member_welcome_complete(request: Request, token: str) -> JSONResponse:
        _require_lan(request)
        _require_same_origin(request)
        body = await _read_json(request, max_bytes=524_288)
        return await _acall(
            service.complete_member_welcome,
            token,
            body,
            base_origin=_request_origin(request),
        )

    async def _proxy_dashboard(request: Request) -> Response:
        _require_lan(request)
        is_owner = service.is_paired_session(request.cookies.get(_SESSION_COOKIE))
        path = request.url.path
        if is_private_work_path(path):
            raise HTTPException(403, "Privé-opdrachten vereisen het lokale eigenaarsdashboard")
        can_show_recovery = (
            is_owner and request.method == "GET" and path in DASHBOARD_DOCUMENT_PATHS
            and requests_html_document(
                request.headers.get("accept", ""), request.headers.get("sec-fetch-dest", ""),
            )
        )

        def _offline_document() -> HTMLResponse:
            return HTMLResponse(recovery_html(unavailable=True), status_code=503, headers={**_SECURITY_HEADERS, "Retry-After": "5"})
        is_holostage_subpath = path == "/internal/v1/dashboard/holostage" or path.startswith(
            "/internal/v1/dashboard/holostage/"
        )
        # Unify owner HoloStage navigation: redirect legacy `/internal/v1/dashboard/holostage` cockpit, pocket & kiosk straight to `/`!
        req_mode = request.query_params.get("mode", "cockpit")
        if (
            request.method == "GET"
            and path in {"/internal/v1/dashboard/holostage", "/internal/v1/dashboard/holostage/"}
            and is_owner
            and req_mode in {"", "cockpit", "pocket", "unifi_screen"}
        ):
            target_url = "/?pocket=1" if req_mode == "pocket" else ("/?kiosk=1" if req_mode == "unifi_screen" else "/")
            return RedirectResponse(url=target_url, status_code=302, headers=_SECURITY_HEADERS)
        # Serve warm Dutch neural voice (`nl-NL-FennaNeural`) for paired HoloStage Pocket / TV Cast speech too!
        if (
            request.method == "POST"
            and path == "/internal/v1/dashboard/holostage/speech-audio"
            and (is_owner or bool(request.cookies.get("eva_holostage_session")))
        ):
            _require_same_origin(request)
            body_sp = await _read_json(request, max_bytes=16_384)
            synth = await asyncio.to_thread(
                service.synthesize_living_speech, str(body_sp.get("text") or "")
            )
            if synth is not None:
                audio_bytes, media_type = synth
                return Response(
                    content=audio_bytes,
                    media_type=media_type,
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                )
        if not is_owner and not is_holostage_subpath:
            if request.method == "GET" and path in DASHBOARD_DOCUMENT_PATHS:
                return RedirectResponse(url="/pair", status_code=302, headers=_SECURITY_HEADERS)
            raise HTTPException(status_code=401, detail="koppeling vereist")
        if request.method not in {"GET", "HEAD"}:
            _require_same_origin(request)
        if path.rstrip("/") == "/internal/v1/dashboard/conversation/remember-voice":
            raise HTTPException(status_code=410, detail="Ongebonden spraakgeheugen is uitgefaseerd")
        raw = await request.body()
        if len(raw) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="invoer te groot")
        try:
            status_code, resp_headers, body_or_iter = await asyncio.to_thread(
                service.open_dashboard_stream,
                method=request.method,
                path=path,
                query=request.url.query,
                headers=dict(request.headers),
                body=raw,
                owner_authenticated=is_owner,
            )
        except Exception as exc:
            err_status = getattr(exc, "status_code", None)
            if can_show_recovery and err_status in {502, 503, 504}:
                return _offline_document()
            if isinstance(err_status, int) and 400 <= err_status < 600:
                raise HTTPException(status_code=err_status, detail=str(exc)) from exc
            raise
        if isinstance(body_or_iter, (bytes, bytearray)):
            if can_show_recovery and status_code in {502, 503, 504}:
                return _offline_document()
            return Response(content=bytes(body_or_iter), status_code=status_code, headers=resp_headers)
        return StreamingResponse(body_or_iter, status_code=status_code, headers=resp_headers)

    @app.api_route(
        "/internal/v1/dashboard",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
    )
    async def proxy_dashboard_root(request: Request) -> Response:
        return await _proxy_dashboard(request)

    @app.api_route(
        "/internal/v1/dashboard/{subpath:path}",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
    )
    async def proxy_dashboard_subpath(request: Request, subpath: str) -> Response:  # noqa: ARG001
        return await _proxy_dashboard(request)

    return app


__all__ = ["create_appliance_wizard_app"]

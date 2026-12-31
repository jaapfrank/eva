"""Fase 4 — Eva HoloStage Full-Screen 3D Stage, LiveKit Continuous Voice, Camera Co-Pilot & Conjure-On-Demand Cards.

Exposes:
- GET  /internal/v1/dashboard/holostage                  -> Full-screen 3D Eva (`cockpit`, `unifi_screen`, `tv_cast`, `pocket`)
- POST /internal/v1/dashboard/holostage/session          -> Exchange `#stg_<token>` pairing fragment for `HttpOnly; SameSite=Strict` cookie
- GET  /internal/v1/dashboard/holostage/manifest.json    -> `Eva Pocket` mobile PWA manifest
- GET  /internal/v1/dashboard/holostage/assets/{name}    -> Stage-authenticated `eva.glb` & Three.js ES modules
- GET  /internal/v1/dashboard/holostage/state            -> Privacy-redacted `EvaHoloStageState/v1` JSON
- POST /internal/v1/dashboard/holostage/speech-audio     -> Neural Dutch TTS audio for ambient Cast TVs & text replies
- POST /internal/v1/dashboard/holostage/action           -> Conjure/dismiss cards, shopping list, biometrics & Cast V2 (`DashCast 84912283`)
- POST /internal/v1/dashboard/holostage/turn-stream      -> Sub-300ms clause-chunked NDJSON stream + live stage card updates
- POST /internal/v1/dashboard/holostage/vision-turn      -> Zero-retention camera co-pilot (`Eva Ziet Echt Mee`) + live voice context
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
from queue import SimpleQueue
from threading import Lock, Thread
import time
from typing import TYPE_CHECKING, Any, Callable, Iterator, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

from eva.adapters.local_tokenizer import native_text
from eva.application.task_runtime import engine
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_conversation import grounded_reply_wire, record_conversation_failure, record_reply_observation, stage_observer
from eva.adapters.api.dashboard_voice import DashboardVoice
from eva.adapters.api.installer_request_json import read_small_json_request
from eva.application.biometric_presence import MAX_PCM_BYTES
from eva.application.cast_v2_protocol import (
    DASHCAST_WEB_RECEIVER_APP_ID,
    DEFAULT_MEDIA_RECEIVER_APP_ID,
    query_or_launch_approved_cast_device,
)
from eva.application.conversation import (
    ConversationModelUsage,
    ConversationTurn,
    GroundedReply,
    silent_completion_scope,
    stream_conversation_text,
)
from eva.application.holostage import (
    STAGE_TOKEN_PATTERN,
    VALID_STAGE_CARD_KINDS,
    HoloStageManager,
    resolve_stage_manager as _resolve_holostage_manager,
    SentenceBoundaryChunker,
)
from eva.contracts.holostage import StageFormFactor

_CORTEX_STATIC_DIR = Path(__file__).resolve().parent / "cortex_static"
_HOLOSTAGE_ASSETS: dict[str, str] = {
    "eva.glb": "model/gltf-binary",
    "three.core.min.js": "text/javascript; charset=utf-8",
    "three.module.min.js": "text/javascript; charset=utf-8",
    "BufferGeometryUtils.js": "text/javascript; charset=utf-8",
    "GLTFLoader.js": "text/javascript; charset=utf-8",
}

_COOKIE_NAME = "eva_holostage_session"
_COOKIE_PATH = "/internal/v1/dashboard/holostage"
_VALID_MODES: tuple[StageFormFactor, ...] = ("cockpit", "unifi_screen", "tv_cast", "pocket")


@dataclass(frozen=True, slots=True)
class _StageViewer:
    kind: Literal["owner", "private_stage", "ambient_stage"]
    label: str
    form_factor: StageFormFactor
    used_cookie: bool
    grant_id: str | None = None
    room_id: str = "woonkamer"
    allow_owner_voice: bool = False


def _has_explicit_owner_authority(access: DashboardAccess, runtime: Any) -> bool:
    return bool(
        access.token is not None
        or getattr(runtime, "_dashboard_owner_principal_id", None)
        or getattr(runtime, "_optional_model_providers", None)
        or getattr(runtime, "_model_provider_control", None)
    )


def _parse_mode(raw: str | None, default: StageFormFactor = "cockpit") -> StageFormFactor:
    if raw in _VALID_MODES:
        return raw  # type: ignore[return-value]
    return default


def _authenticate_stage_viewer(
    request: Request,
    *,
    access: DashboardAccess,
    runtime: Any,
    mgr: HoloStageManager,
    requested_mode: StageFormFactor = "cockpit",
) -> _StageViewer:
    try:
        return native_text().display_viewer(
            request, access, mgr, _has_explicit_owner_authority(access, runtime), requested_mode,
            _VALID_MODES, _COOKIE_NAME, _StageViewer,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _enforce_post_csrf_and_framing(request: Request, *, used_cookie: bool) -> None:
    if failure := native_text().display_post(request):
        status, detail = failure
        raise HTTPException(status_code=status, detail=detail)


_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self' wss: ws: blob: data:; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob: data:; "
    "worker-src 'self' blob:; "
    "base-uri 'none'; frame-ancestors 'self'"
)

_PAIRING_BOOTSTRAP_HTML = """<!doctype html>
<html lang="nl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Eva HoloStage — Apparaatkoppeling</title>
<style>
*{box-sizing:border-box}
html,body{margin:0;width:100%;min-height:100dvh;background:radial-gradient(circle at 50% 38%,rgba(56,189,248,.14),transparent 55%),#060b16;color:#f8fafc;font:15px/1.55 system-ui,-apple-system,sans-serif}
body{display:flex;align-items:center;justify-content:center;padding:20px}
.box{width:100%;max-width:460px;padding:28px;border:1px solid rgba(56,189,248,.32);border-radius:20px;background:rgba(15,25,45,.94);box-shadow:0 22px 50px rgba(0,0,0,.55);text-align:left}
h1{margin:0 0 10px;font-size:1.28rem;letter-spacing:-.01em}
p{color:#cbd5e1;margin:0 0 12px}
.hint{padding:11px 13px;border-radius:12px;background:rgba(8,14,28,.78);border:1px solid rgba(148,163,184,.16);font-size:.86rem;color:#94a3b8;margin-bottom:14px}
.hint a{color:#38bdf8;text-decoration:none;font-weight:600}
.hint a:hover{text-decoration:underline}
form{display:flex;gap:8px;margin-top:10px}
input{flex:1;min-width:0;padding:10px 12px;border-radius:11px;border:1px solid rgba(148,163,184,.28);background:#060b16;color:#f8fafc;font-size:.9rem}
button{padding:10px 15px;border-radius:11px;border:1px solid rgba(110,231,183,.5);background:linear-gradient(135deg,#10b981,#059669);color:#031c14;font-weight:700;font-size:.88rem;cursor:pointer;white-space:nowrap}
button:disabled{opacity:.55;cursor:default}
.err{color:#fda4af;font-size:.86rem;margin-top:10px}
</style>
</head><body><div class="box">
  <h1 id="hdr">🔒 Apparaat nog niet gekoppeld</h1>
  <p id="msg">Dit publieke adres is beveiligd zodat vreemden op internet niet bij Eva kunnen. Koppel deze browser eenmalig (blijft 30 dagen bewaard).</p>
  <div class="hint" id="pc-hint">
    💻 <strong>Zit je op je eigen pc?</strong> Open daar rechtstreeks <a href="http://127.0.0.1:8765/">Eva 3D Stage (127.0.0.1:8765)</a> — direct met microfoon en één warme stem.
  </div>
  <form id="pair-form">
    <input id="pair-in" type="password" autocomplete="off" placeholder="Plak je #stg_ link of koppelcode…" />
    <button id="pair-btn" type="submit">Koppel scherm</button>
  </form>
  <div id="err" class="err" hidden></div>
</div>
<script>
(()=>{
  const hdr=document.getElementById('hdr');
  const msg=document.getElementById('msg');
  const errEl=document.getElementById('err');
  const form=document.getElementById('pair-form');
  const inp=document.getElementById('pair-in');
  const btn=document.getElementById('pair-btn');
  function extractToken(val){
    const s=String(val||'').trim();
    const m=s.match(/stg_[A-Za-z0-9_-]{40,48}/);
    return m?m[0]:'';
  }
  async function pairWithToken(tok){
    errEl.hidden=true;
    hdr.textContent='⏳ Eva HoloStage koppelen…';
    msg.textContent='Bezig met veilige apparaatauthenticatie.';
    btn.disabled=true;
    try{
      const res=await fetch('/internal/v1/dashboard/holostage/session',{
        method:'POST',
        headers:{'content-type':'application/json','x-holostage-client':'1'},
        body:JSON.stringify({token:tok})
      });
      if(!res.ok)throw new Error('rejected');
      if(location.hash){history.replaceState(null,'',location.pathname+location.search);}
      location.reload();
    }catch(_e){
      btn.disabled=false;
      hdr.textContent='🔒 Koppeling niet gelukt';
      msg.textContent='Deze koppelcode is ongeldig of ingetrokken. Maak een nieuwe link aan via ⚙️ Beheer & TV op je pc of gebruik de nieuwste link uit Telegram.';
      errEl.textContent='Controleer of de volledige #stg_ link of code is geplakt.';
      errEl.hidden=false;
    }
  }
  form.addEventListener('submit',(e)=>{
    e.preventDefault();
    const tok=extractToken(inp.value);
    if(!tok){
      errEl.textContent='Plak een geldige #stg_ koppelingslink of stg_ code.';
      errEl.hidden=false;
      return;
    }
    pairWithToken(tok);
  });
  const hashTok=extractToken(location.hash||'');
  if(hashTok){pairWithToken(hashTok);}
})();
</script></body></html>
"""

if TYPE_CHECKING:
    HOLOSTAGE_HTML: str

_STAGE_PAGE = Path(__file__).with_name("dashboard_static") / "holostage.html"


def __getattr__(name: str) -> str:
    # Preserve the text import for integrations without retaining a full Unicode
    # page in workers that never serve it. HTTP sends the original UTF-8 bytes.
    if name == "HOLOSTAGE_HTML":
        return _STAGE_PAGE.read_text(encoding="utf-8")
    raise AttributeError(name)


_StageQueue = SimpleQueue[dict[str, Any] | None]


def _private_reply(body: Any) -> JSONResponse:
    return JSONResponse(body, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


def _stage_stream(
    produce: Callable[[_StageQueue], None], *, vision: bool = False,
    shield_notice: Callable[[], dict[str, Any] | None] | None = None,
    delivered: Callable[[], None] | None = None,
) -> StreamingResponse:
    queue: _StageQueue = SimpleQueue()

    def run() -> None:
        try:
            produce(queue)
        finally:
            queue.put(None)

    def ndjson() -> Iterator[bytes]:
        name = "eva-holostage-vision-stream" if vision else "eva-holostage-stream"
        Thread(target=run, name=name, daemon=True).start()
        finished = False
        while True:
            item = queue.get()
            # A slow client may still have the entire private response pending.
            # Check even at EOF if the producer stopped without publishing a reply.
            if not finished:
                notice = shield_notice() if shield_notice is not None else None
                event = notice or item
                if event is not None:
                    finished = event["type"] in {"final", "error"}
                    yield json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
                    if delivered and notice is None and event["type"] == "final":
                        delivered()
            if item is None:
                return

    return StreamingResponse(
        ndjson(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Content-Type-Options": "nosniff"},
    )


def _viewer_state(mgr: HoloStageManager, viewer: _StageViewer, mode: StageFormFactor,
                  *, redacted: bool = False) -> dict[str, Any]:
    return mgr.build_stage_state(
        viewer_kind="ambient_stage" if redacted else viewer.kind, viewer_label=viewer.label,
        form_factor=mode, allow_owner_voice=viewer.allow_owner_voice and not redacted,
    )


def _owner_stage_stream(
    runtime: Any, mgr: HoloStageManager, viewer: _StageViewer, mode: StageFormFactor,
    *, prompt: str, speaker_text: str, effects: list[str], obs_ledger: Any,
    speaker_match: dict[str, Any] | None = None, vision_ack: dict[str, Any] | None = None,
    member: str | None = None, observed_from: float | None = None,
) -> StreamingResponse:
    vision = vision_ack is not None

    interrupted = False
    shield_lock = Lock()
    usage: ConversationModelUsage | None = None

    def delivered() -> None:
        if usage is not None and member and observed_from is not None:
            record_reply_observation(obs_ledger, member, "holostage", usage,
                                     (time.monotonic() - observed_from) * 1000, vision=vision)

    def blocked(state: dict[str, Any] | None = None) -> bool:
        # Both the producer and the transport can trip this latch. Never
        # resume the same private turn, even when the shield lifts again.
        nonlocal interrupted
        with shield_lock:
            if not interrupted and (
                (state is not None and state["privacy_shield"]["active"])
                or mgr.biometrics.is_privacy_shield_active()[0]
            ):
                interrupted = True
                if vision:
                    mgr.clear_ephemeral_visual_context()
            return interrupted

    def shield_notice() -> dict[str, Any] | None:
        if not blocked():
            return None
        message = (
            "Het privéschild is zojuist geactiveerd doordat een omstander in beeld of gehoor kwam. "
            + ("Het antwoord en de cameracontext zijn direct afgeschermd." if vision
               else "Het persoonlijke antwoord is direct afgeschermd.")
        )
        return {"type": "final", "text": message, "shield_interrupted": True, "stage": _viewer_state(mgr, viewer, mode, redacted=True)}

    def produce(queue: _StageQueue) -> None:
        nonlocal usage
        started = time.monotonic()
        turn: ConversationTurn | None = None
        stage_name = "respond"

        def speak(clauses: list[str]) -> None:
            for clause in clauses:
                if blocked():
                    return
                queue.put({"type": "speech_clause", "text": clause,
                           "elapsed_ms": round((time.monotonic() - started) * 1000)})

        def _on_delta(delta: str) -> None:
            if not blocked():
                queue.put({"type": "stage_delta", "text": delta})
                speak(chunker.feed(delta))

        try:
            chunker = SentenceBoundaryChunker()
            if blocked(vision_ack["stage"] if vision_ack is not None else None):
                return
            if vision_ack is not None:
                queue.put(vision_ack)
            else:
                if speaker_match is not None:
                    queue.put({"type": "speaker_candidate", "match": speaker_match})
                if effects:
                    initial = _viewer_state(mgr, viewer, mode)
                    if blocked(initial):
                        return
                    queue.put({"type": "stage_state", "effects": effects, "stage": initial})

            with silent_completion_scope(), stream_conversation_text(_on_delta):
                turn_res, reply = runtime.dashboard_turn(prompt)
            if not isinstance(turn_res, ConversationTurn) or not isinstance(reply, GroundedReply):
                raise ValueError("owner vision conversation result is invalid" if vision
                                 else "owner conversation result is invalid")
            turn = turn_res
            if not blocked():
                mgr.record_stage_utterance(
                    eva_text=reply.text, speaker_text=speaker_text, privacy_level="private_household",
                )
                speak(chunker.flush())
                final_stage = _viewer_state(mgr, viewer, mode)
                if not blocked(final_stage):
                    usage = reply.model_usage
                    queue.put({"type": "final", "text": reply.text, "reply": grounded_reply_wire(reply),
                               "stage": final_stage})
            stage_name = "after_response"
            runtime.after_response(turn, reply)
        except Exception as exc:
            if stage_name == "respond":
                code = "holostage_vision_turn_failed" if vision else "holostage_turn_failed"
                queue.put({"type": "error", "code": code})
            if obs_ledger is not None:
                try:
                    obs_ledger.record_runtime_fault(critical=False)
                except Exception:
                    pass
            try:
                record_conversation_failure(exc, turn, stage_name)
            except Exception:
                pass

    return _stage_stream(produce, vision=vision, shield_notice=shield_notice, delivered=delivered)


def install_dashboard_holostage(
    app: FastAPI,
    *,
    access: DashboardAccess,
    runtime: Any,
    voice_config: DashboardVoice | None = None,
) -> None:
    _ = voice_config

    def admitted_post(request: Request) -> tuple[HoloStageManager, _StageViewer]:
        mgr = _resolve_holostage_manager(runtime)
        viewer = _authenticate_stage_viewer(request, access=access, runtime=runtime, mgr=mgr)
        _enforce_post_csrf_and_framing(request, used_cookie=viewer.used_cookie)
        return mgr, viewer

    @app.get("/internal/v1/dashboard/holostage")
    def holostage_page(request: Request) -> HTMLResponse:
        mgr = _resolve_holostage_manager(runtime)
        req_mode = _parse_mode(request.query_params.get("mode"))
        try:
            _authenticate_stage_viewer(
                request, access=access, runtime=runtime, mgr=mgr, requested_mode=req_mode
            )
            html_body = _STAGE_PAGE.read_bytes()
        except HTTPException:
            html_body = _PAIRING_BOOTSTRAP_HTML
        return HTMLResponse(
            html_body,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": _CSP_HEADER,
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/internal/v1/dashboard/holostage/session")
    async def establish_stage_device_session(request: Request) -> JSONResponse:
        _enforce_post_csrf_and_framing(request, used_cookie=False)
        payload = await read_small_json_request(request, 2048, "holostage_session")
        raw_token = str(payload.get("token") or "").strip() if isinstance(payload, dict) else ""
        if not STAGE_TOKEN_PATTERN.match(raw_token):
            raise HTTPException(status_code=401, detail="Ongeldige schermkoppelings-code")
        mgr = _resolve_holostage_manager(runtime)
        grant = mgr.authenticate_device_token(raw_token)
        if grant is None:
            raise HTTPException(status_code=401, detail="Schermkoppeling is ongeldig of ingetrokken")

        resp = _private_reply({
            "contract": "EvaHoloStageSession/v1", "grant_id": grant["grant_id"],
            "form_factor": grant["form_factor"], "label": grant["label"],
        })
        is_https = (
            request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
            or request.headers.get("x-holostage-https") == "1"
        )
        resp.set_cookie(
            key=_COOKIE_NAME,
            value=raw_token,
            max_age=30 * 24 * 3600,
            path=_COOKIE_PATH,
            httponly=True,
            samesite="strict",
            secure=is_https,
        )
        return resp

    @app.get("/internal/v1/dashboard/holostage/manifest.json")
    def holostage_pwa_manifest(request: Request) -> JSONResponse:
        mgr = _resolve_holostage_manager(runtime)
        _authenticate_stage_viewer(request, access=access, runtime=runtime, mgr=mgr, requested_mode="pocket")
        return JSONResponse(
            {
                "name": "Eva Pocket — Digitale Huisgenoot",
                "short_name": "Eva Pocket",
                "start_url": "/internal/v1/dashboard/holostage?mode=pocket",
                "display": "standalone",
                "background_color": "#060b16",
                "theme_color": "#060b16",
                "lang": "nl-NL",
            },
            headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/dashboard/holostage/assets/{asset_name}")
    def holostage_static_asset(request: Request, asset_name: str) -> Response:
        mgr = _resolve_holostage_manager(runtime)
        _authenticate_stage_viewer(request, access=access, runtime=runtime, mgr=mgr)
        media_type = _HOLOSTAGE_ASSETS.get(asset_name)
        if media_type is None:
            raise HTTPException(status_code=404, detail="holostage asset not found")
        asset_path = _CORTEX_STATIC_DIR / asset_name
        if not asset_path.is_file():
            raise HTTPException(status_code=404, detail="holostage asset unavailable")
        return FileResponse(
            path=asset_path,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/internal/v1/dashboard/holostage/voice-grant-check")
    def holostage_voice_grant_check(request: Request) -> JSONResponse:
        mgr = _resolve_holostage_manager(runtime)
        viewer = _authenticate_stage_viewer(request, access=access, runtime=runtime, mgr=mgr)
        if not (viewer.kind == "owner" or viewer.allow_owner_voice):
            raise HTTPException(
                status_code=403,
                detail="Live eigenaarsspraak is alleen toegestaan op het persoonlijke Eva Pocket-apparaat van Jaap",
            )
        shield_active, _ = mgr.biometrics.is_privacy_shield_active()
        if shield_active:
            raise HTTPException(
                status_code=403,
                detail="Privéschild is actief: live eigenaarsspraak is tijdelijk afgeschermd",
            )
        return _private_reply({"voice_allowed": True, "viewer_kind": viewer.kind, "label": viewer.label})

    @app.get("/internal/v1/dashboard/holostage/state")
    async def holostage_state(request: Request, mode: str = "cockpit") -> JSONResponse:
        mgr = _resolve_holostage_manager(runtime)
        req_mode = _parse_mode(mode)
        viewer = _authenticate_stage_viewer(
            request, access=access, runtime=runtime, mgr=mgr, requested_mode=req_mode
        )
        can_include_obs = viewer.kind == "owner" and _has_explicit_owner_authority(access, runtime)

        def _build_sync() -> dict[str, Any]:
            payload = _viewer_state(mgr, viewer, req_mode)
            if can_include_obs:
                obs_ledger = getattr(runtime, "_household_observation", None)
                if obs_ledger is not None:
                    try:
                        snap = obs_ledger.snapshot(include_external_probe=False)
                        payload["household_observation_summary"] = native_text().display_summary(snap)
                    except Exception:
                        payload["household_observation_summary"] = None
            return payload

        return _private_reply(await asyncio.to_thread(_build_sync))

    @app.post("/internal/v1/dashboard/holostage/speech-audio")
    async def holostage_speech_audio(request: Request) -> Response:
        """Synthesize neural Dutch speech (`FennaNeural`/`ColetteNeural`/`Piper`) for TV Cast & typed stage replies."""
        admitted_post(request)
        payload = await read_small_json_request(request, 8192, "holostage_speech_audio")
        text = str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""
        if not 1 <= len(text) <= 1500:
            raise HTTPException(status_code=422, detail="Ongeldige spreektekst")
        speech_bridge = getattr(runtime, "_holostage_speech", None)
        if speech_bridge is None or not getattr(speech_bridge, "available", False):
            raise HTTPException(status_code=503, detail="Neurale spraaksynthese niet geconfigureerd")
        result = await asyncio.to_thread(speech_bridge.synthesize_speech, text)
        if result is None:
            raise HTTPException(status_code=502, detail="Spraaksynthese tijdelijk niet beschikbaar")
        audio_bytes, mime_type = result
        return Response(
            content=audio_bytes,
            media_type=mime_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/internal/v1/dashboard/holostage/stt")
    async def holostage_local_stt(request: Request) -> JSONResponse:
        """Offline local Dutch Vosk STT for HoloStage microphone capture when LiveKit/WebRTC is unavailable."""
        admitted_post(request)
        payload = await read_small_json_request(request, 524_288, "holostage_stt")
        pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip() if isinstance(payload, dict) else ""
        if not pcm_b64:
            return _private_reply({"ok": True, "transcript": ""})
        stt_daemon = getattr(runtime, "_holostage_local_stt", None)
        if stt_daemon is None:
            from eva.data_paths import runtime_data_dir
            from eva.operations.appliance_fastpath import LocalDutchWakeWordDaemon
            rt_dir = runtime_data_dir(legacy_override=os.environ.get("EVA_RUNTIME_ROOT"))
            stt_daemon = LocalDutchWakeWordDaemon(rt_dir, auto_warm=False)
            try:
                setattr(runtime, "_holostage_local_stt", stt_daemon)
            except Exception:
                pass
        result = await asyncio.to_thread(stt_daemon.transcribe_pcm16_b64, pcm_b64)
        return _private_reply(result)

    @app.post("/internal/v1/dashboard/holostage/action")
    async def holostage_action(request: Request) -> JSONResponse:
        mgr, viewer = admitted_post(request)
        payload = await read_small_json_request(request, 524_288, "holostage_action")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Ongeldig verzoek")

        authority = viewer.kind == "owner" and _has_explicit_owner_authority(access, runtime)

        def _execute_sync() -> tuple[str, dict[str, Any], dict[str, Any]]:
            message, extra = native_text().stage_dashboard(
                mgr, viewer, payload, runtime, authority, VALID_STAGE_CARD_KINDS, _VALID_MODES,
                MAX_PCM_BYTES, query_or_launch_approved_cast_device, DASHCAST_WEB_RECEIVER_APP_ID,
                DEFAULT_MEDIA_RECEIVER_APP_ID,
            )
            state = _viewer_state(mgr, viewer, viewer.form_factor)
            return message, extra, state

        try:
            message_nl, extra_out, stage_payload = await asyncio.to_thread(_execute_sync)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return _private_reply({"message": message_nl, "stage": stage_payload, **extra_out})

    @app.post("/internal/v1/dashboard/holostage/turn-stream")
    async def holostage_turn_stream(request: Request) -> StreamingResponse:
        """Fase 4C — Low-latency (~250ms first clause) multimodal turn stream with strict bystander & ambient isolation."""
        mgr, viewer = admitted_post(request)
        payload = await read_small_json_request(request, 524_288, "holostage_turn")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Ongeldig verzoek")

        req_mode = _parse_mode(str(payload.get("mode") or viewer.form_factor), viewer.form_factor)
        try:
            raw_text, pcm = engine().stage_turn_request(payload, viewer.kind in ("owner", "private_stage"), MAX_PCM_BYTES)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        finally:
            del payload
        started = time.monotonic()
        obs_ledger = getattr(runtime, "_household_observation", None)

        def _prepare_turn_sync() -> tuple[dict[str, Any] | None, bool, list[str], bool, str | None]:
            sp_match: dict[str, Any] | None = None
            if pcm is not None:
                try:
                    sp_match = mgr.biometrics.observe_voice_pcm(pcm)
                except Exception:
                    sp_match = None

            shield, effects, elapsed = engine().stage_effects(mgr, viewer, raw_text, sp_match, False)
            owner_runtime = (
                (viewer.kind == "owner" or viewer.allow_owner_voice) and not shield
                and _has_explicit_owner_authority(access, runtime) and hasattr(runtime, "dashboard_turn")
            )
            member = stage_observer(obs_ledger, mgr, viewer, req_mode, effects, elapsed,
                                    shield=shield, speaker=sp_match)
            return sp_match, shield, effects, owner_runtime, member

        speaker_match, shield_active, side_effects, owner_runtime, member = await asyncio.to_thread(_prepare_turn_sync)
        if owner_runtime:
            return _owner_stage_stream(
                runtime, mgr, viewer, req_mode, prompt=raw_text, speaker_text=raw_text,
                effects=side_effects, obs_ledger=obs_ledger, speaker_match=speaker_match, member=member, observed_from=started,
            )

        def _produce_shared_stage_stream(queue: _StageQueue) -> None:
            spoken = native_text().display_shared(mgr, viewer, req_mode, raw_text, side_effects, shield_active)
            st = _viewer_state(mgr, viewer, req_mode)
            queue.put({"type": "stage_delta", "text": spoken})
            queue.put({"type": "speech_clause", "text": spoken, "elapsed_ms": round((time.monotonic() - started) * 1000)})
            queue.put({"type": "stage_state", "effects": side_effects, "stage": st})
            queue.put({"type": "final", "text": spoken, "stage": st})
            if member and not st["privacy_shield"]["active"]:
                local = ConversationModelUsage.measured(model_attempts=0, tool_calls=0, input_tokens=0, output_tokens=0)
                record_reply_observation(obs_ledger, member, "holostage", local, (time.monotonic() - started) * 1000)

        return _stage_stream(_produce_shared_stage_stream)

    @app.post("/internal/v1/dashboard/holostage/vision-turn", response_model=None)
    async def holostage_vision_turn(request: Request) -> Response:
        """Fase 4B(3) — Zero-retention camera co-pilot (`Eva Ziet Echt Mee`) grounded in Eva's Single Core."""
        mgr, viewer = admitted_post(request)

        if (
            not (viewer.kind == "owner" or viewer.allow_owner_voice)
            or viewer.form_factor == "tv_cast"
            or not _has_explicit_owner_authority(access, runtime)
        ):
            raise HTTPException(
                status_code=403,
                detail="Live camerameekijken is alleen toegestaan op het persoonlijke Eva Pocket-apparaat of de Cockpit van Jaap",
            )

        payload = await read_small_json_request(request, 2_097_152, "holostage_vision_turn")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Ongeldig verzoek")

        req_mode = _parse_mode(str(payload.get("mode") or viewer.form_factor), viewer.form_factor)
        if req_mode == "tv_cast":
            raise HTTPException(status_code=403, detail="Gedeelde tv-schermen ondersteunen geen camerabeeld")

        shield_active, _ = await asyncio.to_thread(mgr.biometrics.is_privacy_shield_active)
        if shield_active:
            await asyncio.to_thread(mgr.clear_ephemeral_visual_context)
            raise HTTPException(
                status_code=403,
                detail="Privéschild is actief: camerabeeld wordt niet verwerkt zolang er een omstander aanwezig is",
            )

        try:
            frame_bytes, media_type, user_text, source_label, context_only = engine().stage_frame_request(payload)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        finally:
            del payload

        started = time.monotonic()
        vision_bridge = getattr(runtime, "_holostage_vision", None)
        if vision_bridge is None or not getattr(vision_bridge, "available", False):
            raise HTTPException(status_code=503, detail="Visuele waarneming is niet geconfigureerd")

        try:
            receipt = await asyncio.to_thread(
                vision_bridge.analyze_frame,
                frame_bytes,
                media_type=media_type,
                focus_hint=user_text,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except RuntimeError as exc:
            safe_detail = getattr(exc, "detail_nl", None)
            raise HTTPException(
                status_code=502,
                detail=(
                    str(safe_detail)
                    if isinstance(safe_detail, str) and safe_detail.strip()
                    else "Beeldanalyse tijdelijk niet beschikbaar."
                ),
            ) from None
        finally:
            frame_bytes = b""

        obs_ledger = getattr(runtime, "_household_observation", None)

        def _store_and_check_sync() -> tuple[dict[str, Any] | None, list[str], dict[str, Any], str | None]:
            try:
                vis_ctx = mgr.record_ephemeral_visual_context(
                    summary_nl=receipt.summary_nl,
                    source_label=source_label,
                    image_sha256=receipt.image_sha256,
                    ttl_seconds=90,
                )
            except PermissionError:
                mgr.clear_ephemeral_visual_context()
                return None, [], {}, None
            shield, effects, elapsed = engine().stage_effects(mgr, viewer, user_text, None, True)
            if shield:
                mgr.clear_ephemeral_visual_context()
                return None, [], {}, None
            state = _viewer_state(mgr, viewer, req_mode)
            member = stage_observer(obs_ledger, mgr, viewer, req_mode, effects, elapsed,
                                    shield=state["privacy_shield"]["active"], vision=True)
            return vis_ctx, effects, state, member

        vis_ctx, side_effects, initial_stage, member = await asyncio.to_thread(_store_and_check_sync)
        if vis_ctx is None:
            raise HTTPException(
                status_code=403,
                detail="Privéschild geactiveerd tijdens camerawaarneming — beeldcontext direct gewist",
            )
        ack = engine().stage_vision_ack(vis_ctx, receipt, initial_stage, side_effects, context_only)
        if context_only:
            if initial_stage["privacy_shield"]["active"] or (
                await asyncio.to_thread(mgr.biometrics.is_privacy_shield_active)
            )[0]:
                await asyncio.to_thread(mgr.clear_ephemeral_visual_context)
                raise HTTPException(status_code=403, detail="Privéschild geactiveerd tijdens camerawaarneming — beeldcontext direct gewist")
            response = _private_reply(ack)
            if member:
                from starlette.background import BackgroundTask
                response.background = BackgroundTask(record_reply_observation, obs_ledger, member, "holostage",
                    ConversationModelUsage.unmeasured(), (time.monotonic() - started) * 1000)
            return response

        if not hasattr(runtime, "dashboard_turn"):
            raise HTTPException(status_code=503, detail="Eigenaarsgesprek is niet beschikbaar")

        turn_prompt = (
            user_text
            if user_text
            else "Kijk even mee naar wat ik je nu via mijn camera laat zien en reageer kort en behulpzaam."
        )
        return _owner_stage_stream(
            runtime, mgr, viewer, req_mode,
            prompt=turn_prompt, speaker_text=user_text or "[Camerabeeld getoond]",
            effects=side_effects, obs_ledger=obs_ledger,
            vision_ack=ack, member=member, observed_from=started,
        )


__all__ = ["HOLOSTAGE_HTML", "install_dashboard_holostage"]

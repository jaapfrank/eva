"""Version-matched Android assets and local camera signalling for /wand."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from ipaddress import ip_address, ip_network
import json
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from eva.operations.wall_overlay import get_active_wall_overlay, resolve_ha_connection

_LAN = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
_ROUTE = "/internal/v1/appliance/wall-dashboard/"
_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class _DirectConnect(connect):
    def process_redirect(self, exc):
        return exc  # Never authenticate a redirected websocket.


def android_page(request, template, page, assets):
    """Keep the original authenticated HTML for browsers and mismatched releases."""
    ua = request.headers.get("user-agent", "").split()
    if request.url.scheme != "https" or "web" in request.query_params or not any(
            x.startswith("EvaWall/") for x in ua):
        return page
    try:
        version = sha256(template.encode() + (assets / "eva-wall-view.js").read_bytes()
                         + (assets / "eva-wall-overlay.js").read_bytes()).hexdigest()
    except OSError:
        return page
    if "EvaWall/" + version not in ua:
        return page
    school = " data-school" if "/wall-dashboard/school.js" in page else ""
    return ('<!doctype html><html lang="nl"><head><script' + school
            + f' src="/internal/v1/appliance/wall-assets/{version}/wall.js" '
            + 'onerror="var u=new window.URL(window.location.href);u.searchParams.set(\'web\',\'1\');'
              'window.location.replace(u.href)"></script>')


def _local_host(value):
    fields = value.split() if isinstance(value, str) else []
    if len(fields) < 8 or fields[6:8] != ["typ", "host"]:
        return False
    try:
        address = ip_address(fields[4])
    except ValueError:
        return False
    return any(address in net for net in _LAN)


def _video_only(offer):
    if not isinstance(offer, str) or not offer.startswith("v=0\r\n") or len(offer) > 24576:
        return False
    lines = offer.splitlines()
    media = [line for line in lines if line.lower().startswith("m=")]
    return (len(media) == 1 and media[0].startswith("m=video ") and "a=recvonly" in lines
            and not any(line.strip().lower().startswith(("a=candidate", "a=send", "a=remote-candidates",
                                                        "a=sctp", "a=ice-lite")) for line in lines))


async def _signal(ws, token, entity, offer):
    async def read():
        return json.loads(await ws.recv())
    if (await read()).get("type") != "auth_required":
        raise ValueError("Unexpected handshake")
    await ws.send(json.dumps(dict(type="auth", access_token=token)))
    if (await read()).get("type") != "auth_ok":
        raise ValueError("Signalling unavailable")
    await ws.send(json.dumps(dict(id=1, type="camera/webrtc/offer", entity_id=entity, offer=offer)))
    answer, candidates = "", []
    loop = asyncio.get_running_loop()
    until = loop.time() + 3.5
    for _ in range(80):
        try:
            async with asyncio.timeout_at(until):
                msg = await read()
        except TimeoutError:
            break
        if msg.get("id") != 1:
            continue
        ev = msg.get("event") or {}
        if msg.get("success") is False or ev.get("type") == "error":
            raise ValueError("Camera unavailable")
        if ev.get("type") == "answer":
            lines = ev["answer"].splitlines()
            if [x.split()[0] for x in lines if x.startswith("m=")] != ["m=video"]:
                raise ValueError("Video only")
            answer = "\r\n".join(x for x in lines if not x.startswith("a=candidate:")
                                   or _local_host(x)) + "\r\n"
        if ev.get("type") == "candidate":
            c = ev["candidate"]
            if _local_host(c.get("candidate")):
                candidates.append({k: c[k] for k in ("candidate", "sdpMid", "sdpMLineIndex") if k in c})
        if answer and (candidates or "a=candidate:" in answer):
            until = min(until, loop.time() + 0.18)
    if not answer or not (candidates or "a=candidate:" in answer):
        raise ValueError("No direct LAN candidate")
    return {"answer": answer, "candidates": candidates}


_SALT = secrets.token_bytes(32)


def _screen(request: Request) -> str:
    from eva.adapters.api.appliance_wizard import _SESSION_COOKIE

    cookie = request.cookies.get(_SESSION_COOKIE)
    if not cookie:
        raise HTTPException(403)
    return "screen:" + sha256(_SALT + cookie.encode()).hexdigest()[:32]


def submit_wall_turn(service, body, request, session):
    from eva.operations.voice_core_session import submit_voice_turn
    from eva.operations.wall_request import destination

    if body.get("show_on_wall") is not True:
        return submit_voice_turn(service, body)
    def current():
        session(request)
        return _screen(request)
    from eva.operations.wall_playback import requested_screen
    token = destination.set(current)
    try:
        with requested_screen(service.runtime_root, current()):
            return submit_voice_turn(service, body)
    finally:
        destination.reset(token)


def _matches(overlay, request):
    source = overlay.get("source", "")
    return not source.startswith("screen:") or (request is not None and source == _screen(request))


def _active(root, service, key, request=None):
    from eva.operations.wall_dashboard import wall_guest

    ov = get_active_wall_overlay(root)
    if (not key or not ov or key != ov["overlay_id"] or ov["kind"] != "live_camera"
            or not _matches(ov, request) or wall_guest(service, service._load_state())):
        raise HTTPException(403, detail="Geen actieve camerakaart")
    return ov["camera_entity_id"]


def visible_overlay(root, service, session, request):
    from eva.operations.wall_dashboard import wall_guest

    ov = get_active_wall_overlay(root)
    if ov:
        try:
            session(request)
        except HTTPException:
            return None
        if not _matches(ov, request) or wall_guest(service, service._load_state()):
            return None
    return ov


async def checked_stream(stream, root, service, key, session, request):
    loop = asyncio.get_running_loop()
    deadline = 0.0
    try:
        async for part in stream:
            if loop.time() >= deadline:
                try:
                    session(request)
                    await asyncio.to_thread(_active, root, service, key, request)
                except HTTPException:
                    return
                deadline = loop.time() + 1
            yield part
    finally:
        await stream.aclose()


def install_wall_media(app, service, session, origin, read_json, default_root):
    root = Path(getattr(service, "runtime_root", None) or default_root())
    leases = set()

    async def hold(ws, key, request):
        # The HA subscription owns its camera session. Keep signalling alive
        # only while the matching view is authorized. No frames cross here.
        try:
            async with asyncio.timeout(302):
                while True:
                    await asyncio.sleep(1)
                    session(request)
                    await asyncio.to_thread(_active, root, service, key, request)
        except (HTTPException, TimeoutError, OSError, RuntimeError):
            pass
        finally:
            await ws.close()

    @app.post(_ROUTE + "camera-offer")
    async def offer(request: Request):
        session(request)
        origin(request)
        body = await read_json(request)
        key = body.get("overlay_id")
        if not _video_only(body.get("offer")) or set(body) != {"offer", "overlay_id"}:
            raise HTTPException(400, detail="Ongeldig videoverzoek")
        entity = await asyncio.to_thread(_active, root, service, key, request)
        if len(leases) >= 3:
            raise HTTPException(503, detail="Camera bezet")
        reservation = object()
        leases.add(reservation)
        ws = None
        try:
            base, token = await asyncio.to_thread(resolve_ha_connection, root)
            url = urlsplit(base)
            if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError("Invalid origin")
            endpoint = url._replace(scheme="wss" if url.scheme == "https" else "ws").geturl()
            async with asyncio.timeout(4.5):
                ws = await _DirectConnect(endpoint + "/api/websocket", proxy=None, max_size=65536,
                                   open_timeout=2, close_timeout=1)
                result = await _signal(ws, token, entity, body["offer"])
                session(request)
                if await asyncio.to_thread(_active, root, service, key, request) != entity:
                    raise HTTPException(403)
            task = asyncio.create_task(hold(ws, key, request))
            leases.add(task)
            task.add_done_callback(leases.discard)
            ws = None
            return JSONResponse(result, headers=_PRIVATE)
        except (OSError, ValueError, WebSocketException, TimeoutError, KeyError, TypeError,
                AttributeError, RuntimeError):
            raise HTTPException(503, detail="Rechtstreekse video niet beschikbaar") from None
        finally:
            leases.discard(reservation)
            if ws is not None:
                await ws.close()

    @app.post(_ROUTE + "display-status")
    async def report(request: Request):
        session(request)
        origin(request)
        body = await read_json(request, max_bytes=512)
        event = body.get("event")
        if isinstance(event, str) and event.startswith("media-"):
            from eva.operations import wall_playback
            from eva.operations.wall_dashboard import wall_guest
            if (not any(item.startswith("EvaUnifiDisplay/") for item in
                        request.headers.get("user-agent", "").split())
                    or await asyncio.to_thread(lambda: wall_guest(service, service._load_state()))):
                raise HTTPException(403)
            source = _screen(request)
            if event == "media-ready":
                await asyncio.to_thread(wall_playback.register, root, source)
            elif not await asyncio.to_thread(wall_playback.record, root, source,
                                             body.get("overlay_id"), event[6:]):
                raise HTTPException(409)
            elif event != "media-loading":
                print("Eva wall player " + event, flush=True)
        elif event == "local-dashboard":
            print("Eva wall local dashboard ready", flush=True)
        elif event in ("direct-video", "relay-image"):
            from eva.operations.wall_overlay import note_rendered
            key = body.get("overlay_id")
            await asyncio.to_thread(_active, root, service, key, request)
            await asyncio.to_thread(note_rendered, root, key, event)
            print("Eva wall frame received via " + event, flush=True)
        else:
            raise HTTPException(400)
        return JSONResponse({"ok": True}, headers=_PRIVATE)

    return _active

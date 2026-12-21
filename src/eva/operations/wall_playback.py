"""Playback via a single recently registered native display, with player receipts."""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
import secrets
import json
from pathlib import Path
import re
import time
from typing import Any

from eva.operations.mcp_plugins.common import private_file_lock
from eva.operations.wall_overlay import (
    _atomic_write_private_json, _overlay_state_path, _read_overlay_doc,
    get_active_wall_overlay, show_wall_overlay,
)


def _path(root: Path) -> Path:
    return _overlay_state_path(root).with_name("wall-players.json")


def _recent(path: Path) -> dict[str, float]:
    return {key: stamp for key, stamp in (_read_overlay_doc(path) or {}).items()
            if isinstance(stamp, (float, int)) and 0 <= time.time() - stamp < 60}


@contextmanager
def requested_screen(root: Path, source: str) -> Iterator[None]:
    """The gateway can run in a different process. Never take a destination from the model."""
    key = secrets.token_hex(16)
    path = _path(root).with_name("wall-media-requests.json")
    with private_file_lock(_path(root)):
        requests = _requests(root)
        requests[key] = [source, time.time()]
        _atomic_write_private_json(path, requests)
    try:
        yield
    finally:
        with private_file_lock(_path(root)):
            requests = _requests(root)
            requests.pop(key, None)
            _atomic_write_private_json(path, requests)


def _requests(root: Path) -> dict[str, Any]:
    path = _path(root).with_name("wall-media-requests.json")
    return {k: v for k, v in (_read_overlay_doc(path) or {}).items() if 0 <= time.time() - v[1] < 180}


def register(root: Path, source: str) -> None:
    path = _path(root)
    with private_file_lock(path):
        players = _recent(path)
        players[source] = time.time()
        _atomic_write_private_json(path, players)


def record(root: Path, source: str, key: str, state: str) -> bool:
    current = get_active_wall_overlay(root)
    if (not current or current["kind"] != "media" or current["overlay_id"] != key
            or current["source"] != source
            or not re.fullmatch(r"loading|playing|paused|blocked|ended|error-[0-9]{1,4}", state)):
        return False
    _atomic_write_private_json(_path(root).with_name("wall-playback.json"),
                               {"overlay_id": key, "status": state, "at": time.time()})
    return True


def _status(root: Path, key: str) -> str:
    current = get_active_wall_overlay(root)
    if not current or current["overlay_id"] != key:
        return "closed"
    receipt = _read_overlay_doc(_path(root).with_name("wall-playback.json")) or {}
    if receipt.get("overlay_id") != key:
        return "loading"
    if time.time() - receipt["at"] > 65:
        return "unconfirmed"
    return receipt["status"]


def playback(hub: Any, action: str, reference: str) -> dict[str, Any]:
    root = hub.runtime_root
    muted = action == "play_muted"
    if action != "playback":
        if reference.startswith("https://"):
            result = hub.handle_capability_tool({
                "action": "run", "capability_id": "youtube_wall",
                "params_json": json.dumps({"url": reference}),
            }, autonomous=True)
            if not result.get("ok"):
                return {"ok": False, "status": "missing_link_parser",
                        "message_nl": "Gebruik de gecontroleerde videoverwijzing youtube: plus de clipcode."}
            reference = "youtube:" + str(result["output"].get("clip") or "")
        if not re.fullmatch(r"youtube:[a-zA-Z0-9_-]{11}", reference):
            return {"ok": False, "status": "invalid_video"}

    with private_file_lock(_path(root)):
        active = get_active_wall_overlay(root)
        players = _recent(_path(root))
        sources = {v[0] for v in _requests(root).values()}
        if len(sources) > 1:
            return {"ok": False, "status": "ambiguous_display"}
        if active and active["kind"] == "media" and active["source"] not in players:
            active = None
        if sources:
            players = {k: v for k, v in players.items() if k in sources}
            if active and active["source"] not in sources:
                return {"ok": False, "status": "display_busy"}
        if action == "playback":
            if not active or active["kind"] != "media":
                return {"ok": True, "status": "idle", "players": len(players), "playing": False}
        elif len(players) != 1:
            return {"ok": False, "status": "ambiguous_display" if players else "no_player",
                    "message_nl": "Er is geen uniek actief wandscherm met mediaspeler. Vereist Eva Spraak 2.6."}
        elif active:
            if (active.get("media_ref") != reference or active["source"] not in players
                    or active.get("muted") != muted):
                return {"ok": False, "status": "display_busy"}
        else:
            active = show_wall_overlay(root, kind="media", source=next(iter(players)),
                                       media_ref=reference, muted=muted, duration_seconds=14400)
    key = active["overlay_id"]
    state = _status(root, key)
    if action != "playback":
        deadline = time.monotonic() + 6
        while state == "loading" and time.monotonic() < deadline:
            time.sleep(.15)
            state = _status(root, key)
    return {"ok": state == "playing" or action == "playback", "status": state,
            "playing": state == "playing", "muted_on_start": active["muted"],
            "message_nl": "Afspelen bevestigd." if state == "playing" else
            "Een tik is nodig om te starten." if state == "blocked" else
            "Geen bevestiging van afspelen. Lees playback, start geen tweede speler."}

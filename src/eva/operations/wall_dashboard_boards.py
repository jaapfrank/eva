"""Multi-board `/wand` registry, SSRF-safe HA album-art proxy, media transport & readonly live feed (#193)."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import Future
from datetime import UTC, datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from urllib import parse as urllib_parse

from eva.adapters.connectors.home_assistant_rooms import ha_http_request
from eva.adapters.connectors.home_assistant_service_query import read_ha_entity_state
from eva.operations.appliance_fastpath import ha_invoke_service, ha_list_all_states
from eva.operations.wall_dashboard import WallDashboardStore, default_wall_dashboard_config


def resolve_runtime_ha_credentials(runtime_root: Path) -> tuple[str, str]:
    rt = Path(runtime_root)
    url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip().rstrip("/")
    tok = ""
    tok_file = os.environ.get("EVA_HOME_ASSISTANT_TOKEN_FILE", "").strip()
    env_p = rt / "runtime.env"
    if env_p.is_file():
        for raw_ln in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw_ln.strip()
            if s.startswith("EVA_HOME_ASSISTANT_URL=") and not url:
                url = s.split("=", 1)[1].strip().strip('"').strip("'").rstrip("/")
            elif s.startswith("EVA_HOME_ASSISTANT_TOKEN_FILE=") and not tok_file:
                tok_file = s.split("=", 1)[1].strip().strip('"').strip("'")
    if not url:
        from eva.data_paths import appliance_state_candidates

        st_cands = (
            *appliance_state_candidates(rt, include_legacy_workspace=False),
            rt / "wizard" / "appliance-state.json",
            rt / "private" / "appliance-state.json",
            rt / "appliance-state.json",
            rt / "wizard" / "appliance-wizard-state.json",
            rt / "appliance-wizard-state.json",
        )
        for st_cand in st_cands:
            if st_cand.is_file():
                try:
                    d = json.loads(st_cand.read_text(encoding="utf-8"))
                    u = str(((d.get("modules") or {}).get("smart_home") or {}).get("url") or "").strip().rstrip("/")
                    if u:
                        url = u
                        break
                except Exception:
                    pass
    sec_p = Path(tok_file) if tok_file else (rt / "secrets" / "home-assistant-token")
    if sec_p.is_file() and not sec_p.is_symlink():
        try:
            tok = sec_p.read_text(encoding="utf-8").strip()
        except OSError:
            tok = ""
    return url, tok

_MEDIA_ENTITY_RE = re.compile(r"^media_player\.[a-z0-9_]{1,96}$")
_BOARD_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_ALLOWED_MEDIA_ACTIONS = {
    "play_pause": "media_play_pause",
    "media_play_pause": "media_play_pause",
    "play": "media_play",
    "pause": "media_pause",
    "next": "media_next_track",
    "media_next_track": "media_next_track",
    "previous": "media_previous_track",
    "prev": "media_previous_track",
    "media_previous_track": "media_previous_track",
}

_STAGE_MEDIA_LOCK = threading.Lock()
_STAGE_MEDIA_CACHE: tuple[Path, float, dict[str, Any]] | None = None
_STAGE_MEDIA_REFRESHES: dict[Path, Future[dict[str, Any]]] = {}
_LIVE_SECRET_LOCK = threading.Lock()
_SAFE_RASTER_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"})
_HA_MEDIA_PROXY_PATH_RE = re.compile(r"^/api/media_player_proxy/media_player\.[a-z0-9_]{1,96}$")


def clean_board_slug(raw: str | None) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("_-")[:36]
    return s if (s and _BOARD_SLUG_RE.fullmatch(s)) else "gezin"


def _atomic_write_0600(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    raw = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


class WallBoardsRegistry:
    """Manage multiple named live `/wand?bord=<slug>` dashboards backed by `WallDashboardStore`."""

    _LOCK = threading.Lock()

    def __init__(self, mp_dir: Path) -> None:
        self.mp_dir = Path(mp_dir)
        self.boards_dir = self.mp_dir / "wall-boards"
        self.index_file = self.mp_dir / "wall-boards-index.json"

    def _load_index_unlocked(self) -> dict[str, Any]:
        default = {"contract": "EvaWallBoardsIndex/v1", "active_slug": "gezin", "boards": []}
        if not self.index_file.is_file() or self.index_file.is_symlink():
            return default
        try:
            d = json.loads(self.index_file.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return {
                    "contract": "EvaWallBoardsIndex/v1",
                    "active_slug": clean_board_slug(str(d.get("active_slug") or "gezin")),
                    "boards": [dict(b) for b in (d.get("boards") or []) if isinstance(b, dict) and b.get("slug")][:16],
                }
        except Exception:
            pass
        return default

    def store_for_slug(self, slug: str | None = None) -> tuple[str, WallDashboardStore]:
        s = clean_board_slug(slug)
        if s == "gezin":
            return "gezin", WallDashboardStore(self.mp_dir / "wall-dashboard-config.json")
        self.boards_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return s, WallDashboardStore(self.boards_dir / f"{s}.json")

    def list_boards(self, *, main_config: Mapping[str, Any] | None = None) -> tuple[str, list[dict[str, Any]]]:
        with self._LOCK:
            idx = self._load_index_unlocked()
        main_cfg = main_config if main_config is not None else self.store_for_slug("gezin")[1].load()
        out = [{"slug": "gezin", "title": str(main_cfg.get("title") or "Gezinsbord"), "theme": str(main_cfg.get("theme") or "midnight-glass")}]
        seen = {"gezin"}
        for b in idx["boards"]:
            sl = clean_board_slug(str(b.get("slug") or ""))
            if sl in seen:
                continue
            seen.add(sl)
            out.append({"slug": sl, "title": str(b.get("title") or sl.title())[:48], "theme": str(b.get("theme") or "midnight-glass")})
        active = idx["active_slug"] if idx["active_slug"] in seen else "gezin"
        return active, out

    def snapshot_context(
        self, slug: str | None,
    ) -> tuple[str, WallDashboardStore, list[dict[str, Any]], dict[str, Any] | None]:
        """Reuse the default board config for its chooser row and visible snapshot."""
        _, family_store = self.store_for_slug("gezin")
        family_cfg = family_store.load()
        active_slug, boards = self.list_boards(main_config=family_cfg)
        selected = clean_board_slug(slug or active_slug)
        if selected == "gezin":
            return selected, family_store, boards, family_cfg
        _, store = self.store_for_slug(selected)
        return selected, store, boards, None

    def create_or_update_board(
        self,
        *,
        slug_or_title: str,
        title: str = "",
        theme: str = "",
        layout: str = "",
        enabled_widgets: list[str] | None = None,
        pinned_entities: list[str] | None = None,
    ) -> dict[str, Any]:
        slug = clean_board_slug(slug_or_title or title)
        if slug == "gezin" and (slug_or_title or title).strip().lower() not in {"gezin", "gezinsbord", ""}:
            slug = f"bord-{secrets.token_hex(2)}"
        clean_title = re.sub(r"\s+", " ", (title or slug_or_title or slug)).strip()[:48] or "Dashboard"
        _, store = self.store_for_slug(slug)
        base_cfg = store.load() if (self.boards_dir / f"{slug}.json").is_file() or slug == "gezin" else default_wall_dashboard_config()
        patch: dict[str, Any] = {"title": clean_title}
        if theme:
            patch["theme"] = theme
        if layout:
            patch["layout"] = layout
        if enabled_widgets is not None:
            want = {w.strip().lower() for w in enabled_widgets if w.strip()}
            if want:
                patch["widgets"] = [
                    {**w, "enabled": w["type"] in want}
                    for w in base_cfg.get("widgets", [])
                    if isinstance(w, Mapping)
                ]
        if pinned_entities:
            patch["ha_pinned_entities"] = list(pinned_entities)
        saved = store.update_config(patch, updated_by="eva")
        with self._LOCK:
            idx = self._load_index_unlocked()
            idx["active_slug"] = slug
            if slug != "gezin":
                kept = [b for b in idx["boards"] if clean_board_slug(str(b.get("slug"))) != slug]
                kept.append({"slug": slug, "title": saved["title"], "theme": saved["theme"], "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
                idx["boards"] = kept[:15]
            _atomic_write_0600(self.index_file, idx)
        nav = f"/wand?bord={slug}"
        return {"ok": True, "slug": slug, "title": saved["title"], "navigate_url": nav, "wandscherm": saved}

    def select_board(self, slug_or_title: str) -> dict[str, Any]:
        slug = clean_board_slug(slug_or_title)
        _, boards = self.list_boards()
        hit = next((b for b in boards if b["slug"] == slug or b["title"].casefold() == (slug_or_title or "").strip().casefold()), None)
        if hit is None:
            return {"ok": False, "fout": f"Dashboard '{slug_or_title}' bestaat nog niet."}
        chosen = hit["slug"]
        with self._LOCK:
            idx = self._load_index_unlocked()
            idx["active_slug"] = chosen
            _atomic_write_0600(self.index_file, idx)
        return {"ok": True, "slug": chosen, "title": hit["title"], "navigate_url": f"/wand?bord={chosen}"}

    def delete_board(self, slug_or_title: str) -> dict[str, Any]:
        slug = clean_board_slug(slug_or_title)
        if slug == "gezin":
            return {"ok": False, "fout": "Het hoofd-gezinsbord kan niet worden verwijderd."}
        target = self.boards_dir / f"{slug}.json"
        target.unlink(missing_ok=True)
        with self._LOCK:
            idx = self._load_index_unlocked()
            idx["boards"] = [b for b in idx["boards"] if clean_board_slug(str(b.get("slug"))) != slug]
            if idx["active_slug"] == slug:
                idx["active_slug"] = "gezin"
            _atomic_write_0600(self.index_file, idx)
        return {"ok": True, "deleted": slug, "navigate_url": "/wand?bord=gezin"}


def validated_ha_media_picture_path(raw_attr: str, ha_base_url: str) -> str | None:
    """Strictly allow only exact `/api/media_player_proxy/media_player.<id>` paths on the HA origin (SSRF/traversal-safe)."""
    val = (raw_attr or "").strip()
    if not val or "\\" in val or "\r" in val or "\n" in val:
        return None
    base_p = urllib_parse.urlsplit(ha_base_url.rstrip("/"))
    cand_p = urllib_parse.urlsplit(val)
    if cand_p.scheme or cand_p.netloc:
        if (
            cand_p.scheme.lower() != base_p.scheme.lower()
            or (cand_p.hostname or "").lower() != (base_p.hostname or "").lower()
            or cand_p.port != base_p.port
        ):
            return None
    elif val.startswith("//"):
        return None
    if not _HA_MEDIA_PROXY_PATH_RE.fullmatch(cand_p.path) or "%" in cand_p.path:
        return None
    return cand_p.path + (f"?{cand_p.query}" if cand_p.query else "")


def fetch_ha_media_artwork(runtime_root: Path, entity_id: str) -> tuple[bytes, str] | None:
    eid = (entity_id or "").strip().lower()
    if not _MEDIA_ENTITY_RE.fullmatch(eid):
        return None
    ha_url, token = resolve_runtime_ha_credentials(runtime_root)
    if not ha_url or not token:
        return None
    try:
        row = read_ha_entity_state(ha_url, token, eid, timeout=2.5, max_bytes=2 * 1024 * 1024)
    except Exception:
        return None
    if row is None:
        return None
    raw_a = row.get("attributes")
    attrs: Mapping[str, Any] = raw_a if isinstance(raw_a, Mapping) else {}
    rel_path = validated_ha_media_picture_path(str(attrs.get("entity_picture") or ""), ha_url)
    if not rel_path:
        return None
    try:
        st, hdrs, raw = ha_http_request(ha_url, token, "GET", rel_path, timeout=3.5, max_bytes=2 * 1024 * 1024)
    except Exception:
        return None
    if st != 200 or not raw:
        return None
    ctype = str((hdrs or {}).get("content-type") or "").split(";")[0].strip().lower()
    if ctype not in _SAFE_RASTER_MIMES:
        return None
    return raw, ctype


def control_ha_media_player(runtime_root: Path, *, entity_id: str, action: str) -> dict[str, Any]:
    global _STAGE_MEDIA_CACHE
    eid = (entity_id or "").strip().lower()
    if not _MEDIA_ENTITY_RE.fullmatch(eid):
        raise ValueError("Ongeldige media_player entity_id.")
    svc = _ALLOWED_MEDIA_ACTIONS.get((action or "").strip().lower())
    if not svc:
        raise ValueError("Actie moet play_pause, next of previous zijn.")
    ha_url, token = resolve_runtime_ha_credentials(runtime_root)
    if not ha_url or not token:
        raise ValueError("Home Assistant is nog niet gekoppeld.")
    ok = ha_invoke_service(ha_url, token, "media_player", svc, {"entity_id": eid}, timeout=3.5)
    if not ok:
        raise RuntimeError("Home Assistant kon media-actie niet uitvoeren.")
    with _STAGE_MEDIA_LOCK:
        _STAGE_MEDIA_CACHE = (0.0, {"playing": False, "players": []})
    return {"ok": True, "entity_id": eid, "service": svc}


def get_stage_now_playing_cached(runtime_root: Path, *, ttl_s: float = 3.0, guest_mode: bool = False) -> dict[str, Any]:
    """Reuse a fresh result or one outstanding refresh for the same installation."""
    global _STAGE_MEDIA_CACHE
    if guest_mode:
        return {"playing": False, "players": []}
    scope = Path(runtime_root).absolute()
    now_m = time.monotonic()
    with _STAGE_MEDIA_LOCK:
        cached = _STAGE_MEDIA_CACHE
        if cached is not None and cached[0] == scope and now_m - cached[1] < ttl_s:
            return cached[2]
        pending = _STAGE_MEDIA_REFRESHES.get(scope)
        refresh = pending is None
        if pending is None:
            pending = Future()
            _STAGE_MEDIA_REFRESHES[scope] = pending

    if not refresh:
        return pending.result()
    try:
        summary = _read_stage_now_playing(scope)
    except BaseException as error:
        with _STAGE_MEDIA_LOCK:
            del _STAGE_MEDIA_REFRESHES[scope]
        pending.set_exception(error)
        raise
    with _STAGE_MEDIA_LOCK:
        _STAGE_MEDIA_CACHE = (scope, now_m, summary)
        del _STAGE_MEDIA_REFRESHES[scope]
    pending.set_result(summary)
    return summary


def _read_stage_now_playing(runtime_root: Path) -> dict[str, Any]:
    ha_url, token = resolve_runtime_ha_credentials(runtime_root)
    players: list[dict[str, Any]] = []
    if ha_url and token:
        try:
            for row in ha_list_all_states(ha_url, token, timeout=1.8):
                if not isinstance(row, Mapping):
                    continue
                eid = str(row.get("entity_id") or "")
                st_val = str(row.get("state") or "")
                raw_at = row.get("attributes")
                attrs: Mapping[str, Any] = raw_at if isinstance(raw_at, Mapping) else {}
                if eid.startswith("media_player.") and st_val in {"playing", "paused"} and attrs.get("media_title"):
                    has_art = validated_ha_media_picture_path(str(attrs.get("entity_picture") or ""), ha_url) is not None
                    players.append(
                        {
                            "entity_id": eid,
                            "label": str(attrs.get("friendly_name") or eid)[:64],
                            "state": st_val,
                            "title": str(attrs.get("media_title") or "")[:96],
                            "artist": str(attrs.get("media_artist") or "")[:80],
                            "album": str(attrs.get("media_album_name") or "")[:80],
                            "art_url": f"/internal/v1/appliance/wall-dashboard/media-art?entity_id={eid}" if has_art else "",
                        }
                    )
        except Exception:
            players = []
    players.sort(key=lambda p: (0 if p["state"] == "playing" else 1, p["label"]))
    return {
        "playing": any(p["state"] == "playing" for p in players),
        "active": players[0] if players else None,
        "players": players[:4],
    }


def _live_feed_secret(mp_dir: Path) -> bytes:
    key_file = mp_dir / ".live-dashboard-hmac.key"
    with _LIVE_SECRET_LOCK:
        if key_file.is_symlink():
            raise PermissionError("Live dashboard key mag geen symlink zijn")
        if key_file.is_file():
            try:
                raw = key_file.read_bytes()
                if len(raw) >= 32:
                    return raw[:32]
            except OSError:
                pass
        mp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        secret = secrets.token_bytes(32)
        tmp = mp_dir / f".live-dashboard-hmac.{secrets.token_hex(4)}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, secret)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(key_file))
        return secret


def make_live_data_token(mp_dir: Path, *, ttl_seconds: int = 86400) -> str:
    exp = int(time.time()) + max(60, min(7 * 86400, int(ttl_seconds)))
    msg = f"live:{exp}".encode("ascii")
    sig = hmac.new(_live_feed_secret(mp_dir), msg, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_live_data_token(mp_dir: Path, token: str | None) -> bool:
    raw = (token or "").strip()
    if "." not in raw:
        return False
    exp_s, sig = raw.split(".", 1)
    if not exp_s.isdigit() or len(sig) != 64:
        return False
    if int(exp_s) < int(time.time()):
        return False
    expected = hmac.new(_live_feed_secret(mp_dir), f"live:{exp_s}".encode("ascii"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


__all__ = [
    "WallBoardsRegistry",
    "clean_board_slug",
    "control_ha_media_player",
    "fetch_ha_media_artwork",
    "get_stage_now_playing_cached",
    "make_live_data_token",
    "validated_ha_media_picture_path",
    "verify_live_data_token",
]

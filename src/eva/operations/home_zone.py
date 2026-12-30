"""Resolve only the configured household zone against public offline place boundaries."""
from collections.abc import Mapping
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import json
import zlib

from eva.adapters.local_tokenizer import native_text
from eva.data_paths import runtime_data_dir


@lru_cache(maxsize=1)
def _town(path: Path, version: tuple[int, int], lat: float, lon: float) -> str:
    # The cache holds one result. Removal, replacement and zone moves take
    # effect on the next read. Never persist coordinates or a location history.
    lookup = getattr(native_text(), "home_zone_town", None)
    if lookup is None:
        return ""
    import sqlite3
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            rows = db.execute("SELECT name, geometry FROM towns WHERE ? BETWEEN west AND east "
                              "AND ? BETWEEN south AND north", (lon, lat))
            candidates = [(name, zlib.decompress(geometry).decode()) for name, geometry in rows]
    except sqlite3.Error:
        return ""
    return lookup(lat, lon, candidates) or ""


def home_point(row) -> tuple[float, float] | None:
    if not isinstance(row, Mapping) or row.get("entity_id") != "zone.home":
        return None
    state, attrs = row.get("state"), row.get("attributes")
    if (not isinstance(state, str) or state.strip().casefold() in {"", "unknown", "unavailable"}
            or not isinstance(attrs, Mapping)):
        return None
    lat, lon = attrs.get("latitude"), attrs.get("longitude")
    if (not isinstance(lat, (float, int)) or isinstance(lat, bool) or not -90 <= lat <= 90
            or not isinstance(lon, (float, int)) or isinstance(lon, bool) or not -180 <= lon <= 180):
        return None
    return lat, lon


def zone_town(row) -> str:
    point = home_point(row)
    if point is None:
        return ""
    try:
        path = runtime_data_dir() / "geo" / "towns.sqlite"
        info = path.stat()
        return _town(path, (info.st_ino, info.st_mtime_ns), *point)
    except (ImportError, OSError, ValueError, TypeError, zlib.error):
        return ""


def configured_home_town(root: Path) -> str:
    """Explicit private /woonplaats read without a subscription or a full inventory."""
    from eva.adapters.connectors.home_assistant_rooms import ha_http_request
    from eva.operations.wall_dashboard_boards import resolve_runtime_ha_credentials
    try:
        url, token = resolve_runtime_ha_credentials(root)
        if url and token:
            status, _, raw = ha_http_request(url, token, "GET", "/api/states/zone.home",
                                             timeout=2, max_bytes=65536)
            if status == 200:
                return zone_town(json.loads(raw))
    except (OSError, ValueError, RuntimeError):
        pass
    return ""

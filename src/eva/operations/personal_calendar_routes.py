"""€0 `TravelRouteProvider` (Nominatim + OSRM `auto`/`fiets`/`lopen`) & Open-Meteo per-city weather (#192)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time as time_mod
from typing import Any
from urllib import parse as urllib_parse, request as urllib_request
from zoneinfo import ZoneInfo

from eva.operations.ics_rrule_parser import DEFAULT_TZ_NAME, _safe_zone, parse_ics_events

_ALLOWED_PUBLIC_HOSTS = frozenset(
    {
        "nominatim.openstreetmap.org",
        "router.project-osrm.org",
        "api.open-meteo.com",
        "geocoding-api.open-meteo.com",
    }
)
_MODE_PROFILES = {
    "auto": ("driving", "met de auto", 65.0, 1.28),
    "driving": ("driving", "met de auto", 65.0, 1.28),
    "car": ("driving", "met de auto", 65.0, 1.28),
    "fiets": ("cycling", "op de fiets", 17.5, 1.20),
    "cycling": ("cycling", "op de fiets", 17.5, 1.20),
    "bike": ("cycling", "op de fiets", 17.5, 1.20),
    "lopen": ("foot", "lopend", 4.8, 1.18),
    "wandelen": ("foot", "lopend", 4.8, 1.18),
    "foot": ("foot", "lopend", 4.8, 1.18),
}
_WMO_NL: dict[int, str] = {
    0: "onbewolkt",
    1: "vrijwel onbewolkt",
    2: "half bewolkt",
    3: "bewolkt",
    45: "mistig",
    48: "rijpmist",
    51: "lichte motregen",
    53: "motregen",
    55: "stevige motregen",
    61: "lichte regen",
    63: "regen",
    65: "stevige regen",
    71: "lichte sneeuw",
    73: "sneeuw",
    75: "zware sneeuwval",
    80: "lichte regenbuien",
    81: "regenbuien",
    82: "fikse buien",
    95: "onweer",
}


def _default_public_https_json(url: str, *, timeout: float = 4.5) -> Any:
    parsed = urllib_parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_PUBLIC_HOSTS:
        raise PermissionError("Host buiten goedgekeurde publieke route-/weer-API's")
    req = urllib_request.Request(  # noqa: S310
        url,
        headers={"Accept": "application/json", "User-Agent": "Eva2HomeAppliance/1.0 (local-household-assistant)"},
        method="GET",
    )
    with urllib_request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read(262_144)
    return json.loads(raw.decode("utf-8", errors="replace")) if raw else {}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 12742.0 * math.asin(min(1.0, math.sqrt(a)))


def _fresh_geocode(bucket: Mapping[str, Any], location: str, now_ts: float) -> dict[str, Any] | None:
    if len(location) < 2:
        return None
    hit = bucket.get(location.casefold())
    if isinstance(hit, dict) and (now_ts - float(hit.get("ts", 0))) < 30 * 86400:
        return dict(hit)
    return None


def _weather_number(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _current_weather(data: Any, location: str, now_ts: float) -> tuple[dict[str, Any], dict[str, Any]]:
    current = data.get("current") if isinstance(data, Mapping) else None
    if not isinstance(current, Mapping):
        raise ValueError("missing weather observation")
    temperature = _weather_number(current.get("temperature_2m"))
    code = current.get("weather_code")
    condition = _WMO_NL.get(code, "") if type(code) is int else ""
    if temperature is None and not condition:
        raise ValueError("missing weather observation")

    daily = data.get("daily") if isinstance(data, Mapping) else None

    def first(key: str) -> float | None:
        values = daily.get(key) if isinstance(daily, Mapping) else None
        return _weather_number(values[0]) if isinstance(values, list) and values else None

    maximum = first("temperature_2m_max")
    rain = first("precipitation_probability_max")
    probability = round(rain) if rain is not None and 0 <= rain <= 100 else None
    temp = round(temperature, 1) if temperature is not None else None
    parts = [f"{temp}°C"] if temp is not None else []
    if condition:
        parts.append(condition)
    if maximum is not None:
        parts.append(f"max {round(maximum)}°C")
    if probability is not None:
        parts.append(f"regenkans {probability}%")
    report = {"available": True, "location": location, "temperature_c": temp, "condition_nl": condition,
              "rain_prob_pct": probability, "summary_nl": ", ".join(parts), "source": "open_meteo", "ts": now_ts}
    # Rebuild summaries from validated measurements even when using a cached forecast.
    record = {"location": location, "ts": now_ts,
              "current": {"temperature_2m": temp, "weather_code": code if condition else None},
              "daily": {"temperature_2m_max": [maximum], "precipitation_probability_max": [probability]}}
    return report, record


class TravelRouteProvider:
    """Cached €0 geocoding (Nominatim/Open-Meteo), OSRM routing (`auto`/`fiets`/`lopen`), and Open-Meteo weather."""

    _LOCK = threading.Lock()

    def __init__(self, mp_dir: Path, *, http_get_json: Callable[[str], Any] | None = None) -> None:
        self.mp_dir = Path(mp_dir)
        self.cache_file = self.mp_dir / "travel-route-cache.json"
        self._http_get_json = http_get_json or (lambda u: _default_public_https_json(u))

    def _load_cache(self) -> dict[str, Any]:
        if not self.cache_file.is_file() or self.cache_file.is_symlink():
            return {"geocode": {}, "routes": {}, "weather": {}}
        try:
            raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {"geocode": dict(raw.get("geocode") or {}), "routes": dict(raw.get("routes") or {}), "weather": dict(raw.get("weather") or {})}
        except Exception:
            pass
        return {"geocode": {}, "routes": {}, "weather": {}}

    def _save_cache(self, data: dict[str, Any]) -> None:
        self.mp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for key, max_items in (("geocode", 160), ("routes", 120), ("weather", 60)):
            bucket = data.get(key)
            if isinstance(bucket, dict) and len(bucket) > max_items:
                data[key] = dict(sorted(bucket.items(), key=lambda kv: float((kv[1] or {}).get("ts", 0)))[-max_items:])
        tmp = self.mp_dir / f".travel-cache.{secrets.token_hex(4)}.tmp"
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, encoded)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(self.cache_file))

    def geocode(self, query: str) -> dict[str, Any] | None:
        clean = re.sub(r"\s+", " ", (query or "")).strip()[:160]
        if len(clean) < 2:
            return None
        key, now_ts = clean.casefold(), time_mod.time()
        with self._LOCK:
            hit = _fresh_geocode(self._load_cache()["geocode"], clean, now_ts)
            if hit is not None:
                return hit

        result: dict[str, Any] | None = None
        q_nom = urllib_parse.urlencode({"q": clean, "format": "jsonv2", "limit": "1", "accept-language": "nl"})
        try:
            rows = self._http_get_json(f"https://nominatim.openstreetmap.org/search?{q_nom}")
            if isinstance(rows, list) and rows and isinstance(rows[0], Mapping):
                r0 = rows[0]
                result = {"lat": round(float(r0["lat"]), 6), "lon": round(float(r0["lon"]), 6), "label": str(r0.get("name") or str(r0.get("display_name") or clean).split(",")[0]).strip()[:80], "ts": now_ts}
        except Exception:
            result = None

        if result is None:
            city_guess = clean.split(",")[-1].strip() or clean
            q_om = urllib_parse.urlencode({"name": city_guess, "count": "1", "language": "nl", "format": "json"})
            try:
                om = self._http_get_json(f"https://geocoding-api.open-meteo.com/v1/search?{q_om}")
                res_list = om.get("results") if isinstance(om, Mapping) else None
                if isinstance(res_list, list) and res_list and isinstance(res_list[0], Mapping):
                    g0 = res_list[0]
                    result = {"lat": round(float(g0["latitude"]), 6), "lon": round(float(g0["longitude"]), 6), "label": str(g0.get("name") or city_guess)[:80], "ts": now_ts}
            except Exception:
                result = None

        if result is not None:
            with self._LOCK:
                cache = self._load_cache()
                cache["geocode"][key] = result
                self._save_cache(cache)
        return result

    def estimate_route(self, origin: str, destination: str, *, mode: str = "auto") -> dict[str, Any] | None:
        orig_clean = re.sub(r"\s+", " ", (origin or "")).strip()[:160]
        dest_clean = re.sub(r"\s+", " ", (destination or "")).strip()[:160]
        if not orig_clean or not dest_clean:
            return None
        profile, mode_nl, fallback_kmh, detour_factor = _MODE_PROFILES.get((mode or "auto").strip().lower(), _MODE_PROFILES["auto"])
        if orig_clean.casefold() == dest_clean.casefold():
            return {"ok": True, "origin": orig_clean, "destination": dest_clean, "mode": profile, "mode_nl": mode_nl, "duration_min": 0, "distance_km": 0.0, "via_summary": "zelfde locatie", "estimated_offline": False}

        r_key, now_ts = f"{profile}:{orig_clean.casefold()}->{dest_clean.casefold()}", time_mod.time()
        with self._LOCK:
            cache = self._load_cache()
            hit = cache["routes"].get(r_key)
            if isinstance(hit, dict) and (now_ts - float(hit.get("ts", 0))) < 1200:
                return dict(hit)
            geo_ts = time_mod.time()
            g_orig = _fresh_geocode(cache["geocode"], orig_clean, geo_ts)
            g_dest = _fresh_geocode(cache["geocode"], dest_clean, geo_ts)
        del cache  # The source call needs at most the two copied geocodes.

        if g_orig is None:
            g_orig = self.geocode(orig_clean)
        if g_dest is None:
            g_dest = self.geocode(dest_clean)
        if not g_orig or not g_dest:
            return None

        coords = f"{g_orig['lon']},{g_orig['lat']};{g_dest['lon']},{g_dest['lat']}"
        out: dict[str, Any] | None = None
        try:
            payload = self._http_get_json(f"https://router.project-osrm.org/route/v1/{profile}/{coords}?overview=false&steps=true")
            routes = payload.get("routes") if isinstance(payload, Mapping) else None
            if isinstance(routes, list) and routes and isinstance(routes[0], Mapping):
                rt = routes[0]
                dur_min = max(1, int(math.ceil(float(rt.get("duration") or 60.0) / 60.0)))
                dist_km = round(float(rt.get("distance") or 0.0) / 1000.0, 1)
                roads: list[str] = []
                for leg in rt.get("legs") or []:
                    if not isinstance(leg, Mapping):
                        continue
                    for st in sorted((s for s in (leg.get("steps") or []) if isinstance(s, Mapping)), key=lambda s: float(s.get("distance") or 0.0), reverse=True):
                        nm = str(st.get("ref") or st.get("name") or "").strip()
                        if nm and nm not in roads and len(nm) <= 36:
                            roads.append(nm)
                        if len(roads) >= 2:
                            break
                out = {"ok": True, "origin": g_orig.get("label") or orig_clean, "destination": g_dest.get("label") or dest_clean, "mode": profile, "mode_nl": mode_nl, "duration_min": dur_min, "distance_km": dist_km, "via_summary": f"via {', '.join(roads)}" if roads else "", "estimated_offline": False, "ts": now_ts}
        except Exception:
            out = None

        if out is None:
            road_km = max(0.3, round(_haversine_km(g_orig["lat"], g_orig["lon"], g_dest["lat"], g_dest["lon"]) * detour_factor, 1))
            dur_min = max(2, int(math.ceil((road_km / fallback_kmh) * 60.0)))
            out = {"ok": True, "origin": g_orig.get("label") or orig_clean, "destination": g_dest.get("label") or dest_clean, "mode": profile, "mode_nl": mode_nl, "duration_min": dur_min, "distance_km": road_km, "via_summary": "", "estimated_offline": True, "ts": now_ts}

        with self._LOCK:
            cache = self._load_cache()
            cache["routes"][r_key] = out
            self._save_cache(cache)
        return dict(out)

    def fetch_weather_for_location(self, location_name: str, *, ha_weather: Mapping[str, Any] | None = None, prefer_ha: bool = False) -> dict[str, Any]:
        clean_loc = re.sub(r"\s+", " ", (location_name or "")).strip()[:120]
        if (prefer_ha or not clean_loc) and ha_weather and ha_weather.get("available"):
            temp, cond = ha_weather.get("temperature"), str(ha_weather.get("condition") or "").strip()
            return {"available": True, "location": clean_loc or str(ha_weather.get("label") or "Thuis"), "temperature_c": temp, "condition_nl": cond, "rain_prob_pct": None, "summary_nl": f"{temp}°C ({cond})" if temp is not None else cond, "source": "home_assistant"}
        if not clean_loc:
            return {"available": False, "location": "", "summary_nl": "Woonplaats nog niet ingesteld"}

        w_key, now_ts = clean_loc.casefold(), time_mod.time()
        with self._LOCK:
            cache = self._load_cache()
            hit = cache["weather"].get(w_key)
            if isinstance(hit, dict):
                stamp = _weather_number(hit.get("ts"))
                if stamp is not None and 0 <= now_ts - stamp < 1200:
                    try:
                        return _current_weather(hit, str(hit.get("location") or clean_loc), stamp)[0]
                    except ValueError:
                        pass  # Legacy summaries cannot distinguish missing data from weather code 0.
            geo = _fresh_geocode(cache["geocode"], clean_loc, time_mod.time())
        del cache

        if geo is None:
            geo = self.geocode(clean_loc)
        if not geo:
            return {"available": False, "location": clean_loc, "summary_nl": f"Geen weerdata gevonden voor {clean_loc}"}

        q = urllib_parse.urlencode({"latitude": str(geo["lat"]), "longitude": str(geo["lon"]), "current": "temperature_2m,precipitation,weather_code,wind_speed_10m", "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max", "forecast_days": "2", "timezone": DEFAULT_TZ_NAME})
        try:
            data = self._http_get_json(f"https://api.open-meteo.com/v1/forecast?{q}")
            res, record = _current_weather(data, str(geo.get("label") or clean_loc), now_ts)
            with self._LOCK:
                cache = self._load_cache()
                cache["weather"][w_key] = record
                self._save_cache(cache)
            return dict(res)
        except Exception:
            return {"available": False, "location": clean_loc, "summary_nl": f"Weer voor {clean_loc} tijdelijk onbereikbaar"}


def _to_zone(dt: datetime, zone: ZoneInfo) -> datetime:
    return dt.astimezone(zone) if dt.tzinfo is not None else dt.replace(tzinfo=zone)


def _parse_iso_in_zone(iso_str: str, zone: ZoneInfo) -> datetime | None:
    try:
        return _to_zone(datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")), zone)
    except ValueError:
        return None


def _slot_due_within_window(now_local: datetime, slot_cfg: str, *, is_weekly: bool) -> bool:
    s = slot_cfg.strip().upper()
    if not s:
        return False
    if is_weekly:
        parts = s.split()
        if len(parts) != 2 or parts[0] != ("MO", "TU", "WE", "TH", "FR", "SA", "SU")[now_local.weekday()]:
            return False
        hhmm = parts[1]
    else:
        hhmm = s
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", hhmm)
    if not m:
        return False
    return 0 <= ((now_local.hour * 60 + now_local.minute) - (int(m.group(1)) * 60 + int(m.group(2)))) <= 15


def _atomic_write_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


def guest_state_blocks_private_view(doc: object) -> bool:
    """Only absent or explicitly disabled guest flags permit a private view."""
    if not isinstance(doc, Mapping):
        return True
    living = doc.get("living", {})
    return (not isinstance(living, Mapping)
            or doc.get("guest_mode_active", False) is not False
            or living.get("guest_mode", False) is not False
            or living.get("guest_mode_active", False) is not False)


def _is_guest_mode(runtime_root: Path) -> bool:
    from eva.data_paths import appliance_state_candidates

    primary = appliance_state_candidates(runtime_root, include_legacy_workspace=False)[0]
    work_state = runtime_root / "work" / "appliance-state.json"
    candidates = dict.fromkeys((
        primary,
        work_state,
        runtime_root / "wizard" / "appliance-state.json",
        runtime_root / "private" / "appliance-state.json",
        runtime_root / "appliance-state.json",
        runtime_root / "wizard" / "appliance-wizard-state.json",
        runtime_root / "appliance-wizard-state.json",
    ))
    primary_readable = False
    legacy_uncertain = False
    for cand in candidates:
        try:
            if not stat.S_ISREG(cand.lstat().st_mode):
                raise ValueError("appliance state is not a regular file")
            doc = json.loads(cand.read_text(encoding="utf-8"))
            if guest_state_blocks_private_view(doc):
                return True
            if cand == primary:
                primary_readable = True
        except FileNotFoundError:
            continue
        except (ValueError, RecursionError):
            return True
        except OSError:
            if cand in (primary, work_state):
                return True
            legacy_uncertain = True
    # Keep honoring readable legacy guest flags; an inaccessible historical
    # path cannot override a successfully read primary installation state.
    return legacy_uncertain and not primary_readable


__all__ = ["DEFAULT_TZ_NAME", "TravelRouteProvider", "_atomic_write_json_0600", "_default_public_https_json", "_is_guest_mode", "_parse_iso_in_zone", "_safe_zone", "_slot_due_within_window", "_to_zone", "parse_ics_events"]

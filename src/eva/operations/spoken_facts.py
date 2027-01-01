"""Answer public, read-only questions within one active speech lease."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
import logging
import math
import re
import threading
import time
from zoneinfo import ZoneInfo

from eva.adapters.local_tokenizer import native_text
from eva.operations.spoken_fact_request import FactRequest, parse_fact
from eva.operations.spoken_numbers import spoken_numbers

_LOG = logging.getLogger(__name__)
_SCOPE = object()
_DAYS = "maandag dinsdag woensdag donderdag vrijdag zaterdag zondag".split()
_MONTHS = "januari februari maart april mei juni juli augustus september oktober november december".split()


@dataclass
class _CallFacts:
    # No transcript, speaker information, raw sensor data or address.
    lock: threading.Lock = field(default_factory=threading.Lock)
    last: FactRequest | None = None
    answered: float = 0
    reply: str | None = None


def _number(value, low=-100, high=100):
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        return None
    return value


def _fmt(number):
    return f"{number:.1f}".removesuffix(".0").replace(".", ",")


def _degrees(number):
    return f"{_fmt(number)} {'graad' if abs(number) == 1 else 'graden'}"


def _when(day, today):
    return {0: "Vandaag", 1: "Morgen", 2: "Overmorgen", -1: "Gisteren"}.get(
        (day - today).days, _DAYS[day.weekday()].capitalize()
    )


def _calendar(req, today):
    day = req.day
    if day is None:
        return None
    label = _when(day, today)
    verb = "was" if day < today else "is"
    if req.focus == "week":
        return f"{label} {verb} het week {day.isocalendar().week}."
    weekday = _DAYS[day.weekday()]
    if req.focus == "weekday":
        return f"{label} {verb} het {weekday}."
    return f"{label} {verb} het {weekday} {day.day} {_MONTHS[day.month - 1]} {day.year}."


def _forecast_row(data, entity, day, zone):
    # Forecast lists can start yesterday or tomorrow. Never assume a fixed position.
    if not isinstance(data, dict):
        return None
    service = data.get("service_response")
    result = service.get(entity) if isinstance(service, dict) else None
    rows = result.get("forecast") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        at = row.get("datetime") if isinstance(row, dict) else None
        if not isinstance(at, str):
            continue
        try:
            if len(at) == 10:
                local_date = date.fromisoformat(at)
            else:
                stamp = datetime.fromisoformat(at)
                if stamp.tzinfo is None:
                    continue
                local_date = stamp.astimezone(zone).date()
        except (ValueError, OverflowError):
            continue
        if local_date == day:
            return row
    return None


def ha_daily_forecast(url, token, entity):
    # Ordinary speech must not import the whole appliance gateway for weather.
    from eva.operations.appliance_fastpath import ha_daily_forecast as forecast
    return forecast(url, token, entity)


def _weather_line(req, now, row, units):
    from eva.operations.appliance_fastpath import _WEATHER_STATE_NL

    if not isinstance(row, dict):
        return None
    current = req.day is None
    label = "Nu" if current else _when(req.day, now.date())
    return native_text().voice_weather(req.focus, current, label, row, units, _WEATHER_STATE_NL)


def _weather(engine, req, now):
    if engine is None:
        return None
    connection = engine._ha_connection_params()
    if not connection:
        return None
    url, token, _ = connection
    # Use the same enabled HA connection as the dashboard, never a model-selected
    # URL, service or action. Only forecast fields are projected to the speaker.
    stations = [row for row in engine._fetch_ha_states(url, token)
                if str(row.get("entity_id") or "").startswith("weather.")]
    home = [s for s in stations if s.get("entity_id") in ("weather.forecast_thuis", "weather.home", "weather.thuis")]
    choices = home or stations
    if len(choices) != 1:
        return None
    source = choices[0]
    if source.get("state") in (None, "", "unavailable", "unknown"):
        return None
    entity = source["entity_id"]
    units = source.get("attributes")
    if not isinstance(units, dict) or not re.fullmatch(r"weather\.[a-z0-9_]+", entity):
        return None
    if req.day is None:
        return _weather_line(req, now, {**units, "condition": source.get("state")}, units)
    row = _forecast_row(ha_daily_forecast(url, token, entity), entity, req.day, now.tzinfo)
    return _weather_line(req, now, row, units)


def public_fact_reply(service, call, text, *, instant=None, clock_only=False):
    """The caller checks the lease on both sides. A miss always uses normal routing."""
    fresh = text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()
    extensions = getattr(call, "extensions", {})
    if not fresh or len(fresh) > 400:
        extensions.pop(_SCOPE, None)
        return None
    previous = extensions.get(_SCOPE)
    start = time.monotonic()
    try:
        # Keep unrelated speech independent of profile I/O and network waits.
        day = date.today()
        prior = previous.last if previous and 0 <= start - previous.answered < 90 else None
        probe = parse_fact(fresh, day, previous=prior)
        if clock_only and (probe is None or probe.kind != "clock"):
            return None
        if probe is None:
            if previous is not None:
                extensions.pop(_SCOPE, None)
            if re.fullmatch(r"(?:(?:hé |hey )?eva[ ,]+)?ben je er nog[ ?!.]*", fresh, re.I):
                return "Ja, ik ben er."
            return spoken_numbers(fresh)
        profile = service._load_state().get("profile") or {}
        zone = ZoneInfo(profile.get("time_zone") or "Europe/Amsterdam")
        now = datetime.now(zone) if instant is None else instant.astimezone(zone)
        facts = extensions.setdefault(_SCOPE, _CallFacts())
        with facts.lock:
            age = time.monotonic() - facts.answered
            current = facts.last if 0 <= age < 90 else None
            # Reinterpret only when the local day or a concurrent turn changed.
            req = probe if day == now.date() and current == prior else parse_fact(fresh, now.date(), previous=current)
            if req is None:
                return None
            reused = req.kind == "weather" and req == facts.last and 0 <= age < 15 and bool(facts.reply)
            if reused:
                answer = facts.reply
            elif req.kind == "clock":
                answer = f"Het is nu {now:%H:%M}."
            elif req.kind == "date":
                answer = _calendar(req, now.date())
            else:
                answer = _weather(getattr(service, "_fastpath", None), req, now)
            if not reused:
                facts.last, facts.reply, facts.answered = req, answer, time.monotonic()
            _LOG.info("Spoken fact kind=%s available=%s reused=%s elapsed_ms=%d",
                      req.kind, bool(answer), reused, (time.monotonic()-start)*1000)
            return answer
    except Exception as exc:
        _LOG.info("Spoken fact fallback error=%s", type(exc).__name__)
        return None

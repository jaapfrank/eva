"""Read the configured calendar collection or subscription, without guessing sources."""

from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
import http.client
import re
from typing import Any
from xml.etree import ElementTree

from eva.operations.ics_rrule_parser import DEFAULT_TZ_NAME, _safe_zone, parse_ics_events

_CALDAV = "{urn:ietf:params:xml:ns:caldav}"
_DAV = "{DAV:}"
_MAX_REPLY = 2 * 1024 * 1024


def _ics_payload(text: str) -> str:
    payload = text.strip()
    begin, end = "BEGIN:VCALENDAR", "END:VCALENDAR"
    # Check only the boundary lines; one extra character detects a line that
    # continues beyond the marker without splitting every interior line.
    first = payload[:len(begin) + 1].splitlines()
    last = payload[-(len(end) + 1):].splitlines()
    if not first or first[0].upper() != begin or last[-1].upper() != end:
        raise ValueError("Ongeldig iCalendar-antwoord")
    return payload


def _calendar_data(raw: bytes) -> str:
    xml = raw.decode("utf-8-sig")
    if "<!DOCTYPE" in xml.upper() or "<!ENTITY" in xml.upper():
        raise ValueError("DTD's zijn niet toegestaan in agenda-antwoorden")
    root = ElementTree.fromstring(xml)  # noqa: S314 - bounded UTF-8 input; DTD/entities rejected above.
    if root.tag != f"{_DAV}multistatus":
        raise ValueError("Geen CalDAV-multistatus")
    calendars: list[str] = []
    for response in root.findall(f"{_DAV}response"):
        for propstat in response.findall(f"{_DAV}propstat"):
            if not re.fullmatch(r"HTTP/\S+ 200(?: .*)?", propstat.findtext(f"{_DAV}status", "").strip()):
                continue
            data = propstat.findtext(f"{_DAV}prop/{_CALDAV}calendar-data", "")
            if data:
                calendars.append(_ics_payload(data))
                break
        else:
            raise ValueError("Een CalDAV-agenda-item is niet bevestigd")
    return "\n".join(calendars)


def read_vault_calendar(
    request: Callable[..., tuple[int, dict[str, str], bytes]],
    *, url: str, ics_feed: bool, headers: dict[str, str], verify_tls: bool,
    now: datetime, days: int,
) -> dict[str, Any]:
    """One bounded read of the configured source. An unavailable source is not an empty calendar."""
    extra: dict[str, Any] = {}
    if not ics_feed:
        zone = _safe_zone(DEFAULT_TZ_NAME)
        start = datetime.combine(now.astimezone(zone).date(), time.min, tzinfo=zone)
        stamp = "%Y%m%dT%H%M%SZ"
        lower = start.astimezone(UTC).strftime(stamp)
        upper = (start + timedelta(days=days)).astimezone(UTC).strftime(stamp)
        extra["body_bytes"] = (
            '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            '<d:prop><c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR">'
            f'<c:comp-filter name="VEVENT"><c:time-range start="{lower}" end="{upper}"/>'
            '</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>'
        ).encode("ascii")
        headers = {**headers, "Depth": "1", "Content-Type": "application/xml; charset=utf-8"}
    try:
        status, _, raw = request(url, "GET" if ics_feed else "REPORT", url, headers=headers,
                                 verify_tls=verify_tls, timeout=4.0, **extra)
        if status != (200 if ics_feed else 207):
            return {"ok": False, "status": "calendar_unavailable", "http_status": status,
                    "message_nl": f"De gekoppelde agenda gaf geen toegang tot afspraken (HTTP {status})."}
        if len(raw) > _MAX_REPLY:
            raise ValueError("Agenda-antwoord te groot")
        payload = _ics_payload(raw.decode("utf-8-sig")) if ics_feed else _calendar_data(raw)
        events = parse_ics_events(payload, now=now, days=days, limit=30)
    except (OSError, http.client.HTTPException):
        return {"ok": False, "status": "calendar_unavailable",
                "message_nl": "Ik kon de gekoppelde agenda niet op tijd uitlezen."}
    except (ValueError, ElementTree.ParseError):
        return {"ok": False, "status": "calendar_invalid_response",
                "message_nl": "De koppeling gaf geen leesbare agenda terug. Dit betekent niet dat je agenda leeg is."}
    return {"ok": True, "events": events, "summary_nl": f"Agenda ({len(events)} afspraken)."}

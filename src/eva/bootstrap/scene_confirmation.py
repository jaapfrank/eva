"""Local evidence for a running, explicitly configured Home Assistant automation.

Home Assistant owns the schedule, calendar, stop switch and delivery. A heartbeat
can answer only a current run, with a boolean, never a service call or photo.
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock, Thread
from zoneinfo import ZoneInfo

import httpx2 as httpx

from eva.operations.protect_highres_capture import capture_protect_highres_frame
from eva.operations.scene_confirmation import confirms, fingerprint

_LOG = logging.getLogger(__name__)


def active_run(state, rule, now):
    attrs = state.get("attributes", {})
    if (state.get("entity_id") != rule["entity"] or state.get("state") != "on"
            or attrs.get("id") != rule["id"] or attrs.get("current", 0) != 1):
        return None
    fired = datetime.fromisoformat(attrs["last_triggered"])
    if not 1 <= (now - fired).total_seconds() <= 210:
        return None
    local = fired.astimezone(ZoneInfo(rule["zone"]))
    if local.strftime("%H:%M") not in rule["times"]:
        return None
    return fired


def observe(rule, read, capture, publish, clock):
    run = active_run(read(), rule, clock())
    if run is None:
        return "idle"
    result = False
    for attempt in range(2):
        if attempt and active_run(read(), rule, clock()) != run:
            return "expired"
        frame = capture(camera_hint=rule["camera"], min_width=rule["size"][0],
                        required_source=(rule["controller"], rule["camera_id"]))
        if not frame or frame[2] != rule["camera"]:
            return "unavailable"
        patches = fingerprint(frame[0], tuple(rule["size"]), rule["regions"])
        result = confirms(patches, rule["references"], rule["minimum"])
        if result:
            break
    if active_run(read(), rule, clock()) != run:
        return "expired"
    publish({"automation": rule["id"], "run": int(run.timestamp()), "confirmed": result})
    return "confirmed" if result else "uncertain"


def check(rule):
    url = os.environ["EVA_HOME_ASSISTANT_URL"].rstrip("/") + "/api/"
    token = Path(os.environ["EVA_HOME_ASSISTANT_TOKEN_FILE"]).read_text().strip()
    if not re.fullmatch(r"automation\.[a-z0-9_]+", rule["entity"]):
        raise ValueError("invalid automation")
    with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + token},
                      follow_redirects=False, trust_env=False, timeout=5) as client:
        return observe(
            rule, lambda: client.get("states/" + rule["entity"]).raise_for_status().json(),
            capture_protect_highres_frame,
            lambda data: client.post("events/eva_scene_checked", json=data).raise_for_status(),
            lambda: datetime.now(UTC),
        )


def scene_hook():
    """No polling outside the opt-in slots. Never block conversation or other timers."""
    path = os.environ.get("EVA_SCENE_CONFIRMATION_FILE")
    if not path:
        return None
    lock = Lock()

    def work(rule):
        try:
            status = check(rule)
            if status != "idle":
                _LOG.warning("Scene confirmation: %s", status)
        except Exception as exc:
            _LOG.warning("Scene check failed: %s", type(exc).__name__)
        finally:
            lock.release()

    def tick(now):
        try:
            rule = json.loads(Path(path).read_bytes())
            if rule.get("enabled") is not True:
                return
            local = now.astimezone(ZoneInfo(rule["zone"]))
            if not any(0 <= (local - local.replace(
                    hour=int(t[:2]), minute=int(t[3:]), second=0, microsecond=0)
                    ).total_seconds() < 240 for t in rule["times"]):
                return
            if lock.acquire(blocking=False):
                try:
                    Thread(target=work, args=(rule,), name="eva-scene", daemon=True).start()
                except Exception:
                    lock.release()
                    raise
        except Exception as exc:
            _LOG.warning("Invalid scene configuration: %s", type(exc).__name__)

    return tick

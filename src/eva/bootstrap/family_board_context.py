"""Build the family board view and its evidence for an already verified member."""
from __future__ import annotations

import json
import logging
import os
from zoneinfo import ZoneInfo

from eva.bootstrap.personal_day import local_plans
from eva.contracts.canonical_json import canonical_sha256

_LOG = logging.getLogger(__name__)


def local_time(now):
    return now.astimezone(ZoneInfo(os.environ.get("EVA_TIMEZONE") or "Europe/Amsterdam"))


def board_for(board, name):
    """Only explicit family entries or entries addressed to this verified member."""
    if board.get("contract") != "EvaFamilyBoard/v1":
        return {}
    result = {}
    # Groceries have separate provider authority. Never project a stale local copy.
    for key in ("focus_items", "pinned_note"):
        rows = [board.get(key)] if key == "pinned_note" else board.get(key, [])
        items = []
        for row in rows:
            if not isinstance(row, dict) or row.get("done", False) is not False:
                continue
            who = str(row.get("for_whom") or "").strip().casefold()
            if who not in {"gezin", name.casefold()}:
                continue
            label = str(row.get("text" if key == "pinned_note" else "label") or "").strip()
            if label:
                detail = str(row.get("detail") or "").strip() if key == "focus_items" else ""
                items.append({"text": label[:200], "detail": detail[:140],
                    "for": "family" if who == "gezin" else "self",
                    "updated": str(row.get("updated_at", ""))[:25]})
            if len(items) >= 5:
                break
        if items:
            result[key] = items
    return result


def board_facts(root, name, now):
    local = local_time(now)
    path = root / "family-board.json"
    board = board_for(json.loads(path.read_bytes()), name) if path.is_file() else {}
    facts = {"person": name, "board": board, "date": local.date().isoformat()}
    try:
        plans = local_plans(root, name, local)
        if plans:
            facts["board_dates"] = plans
    except Exception as exc:
        _LOG.debug("Local agenda unavailable: %s", type(exc).__name__)
    return facts


def plan_facts(facts, member, now):
    board = {k: v for k, v in facts["board"].items() if k == "focus_items"}
    view = {k:v for k,v in facts.items() if k != "board_dates"}
    dates = local_plans(member[0], member[2], local_time(now), upcoming=True)
    if dates:
        view["board_dates"] = dates
    return {**view, "board": board}


def facts_proof(facts, project, selection=None):
    if project:
        data = {k: v for k, v in facts.items() if k not in ("date", "board", "board_dates", "projects")}
        if selection:
            data["selection"] = [selection.get("path"), selection.get("branch")]
        return canonical_sha256(data)
    return canonical_sha256({k: v for k, v in facts.items() if k not in ("date", "project", "projects")})

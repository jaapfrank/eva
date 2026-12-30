"""Build the family board view and its evidence for an already verified member."""
from __future__ import annotations

import json
import logging

from eva.application.cron_schedule import configured_timezone
from eva.application.task_runtime import engine
from eva.bootstrap.personal_day import local_plans
from eva.contracts.canonical_json import canonical_sha256

_LOG = logging.getLogger(__name__)


def local_time(now):
    return now.astimezone(configured_timezone())


def board_for(board, name):
    """Only explicit family entries or entries addressed to this verified member."""
    return engine().household_board_for(board, name)


def _board_dates(member, local, *, upcoming=False):
    return local_plans(member[0], member[2], local, upcoming=upcoming,
                       member_id=member[5] if len(member) > 5 else "")


def board_facts(member, now):
    root, name = member[0], member[2]
    local = local_time(now)
    path = root / "family-board.json"
    board = board_for(json.loads(path.read_bytes()), name) if path.is_file() else {}
    facts = {"person": name, "board": board, "date": local.date().isoformat()}
    try:
        plans = _board_dates(member, local)
        if plans:
            facts["board_dates"] = plans
    except Exception as exc:
        _LOG.debug("Local agenda unavailable: %s", type(exc).__name__)
    return facts


def plan_facts(facts, member, now):
    board = {k: v for k, v in facts["board"].items() if k == "focus_items"}
    view = {k:v for k,v in facts.items() if k != "board_dates"}
    dates = _board_dates(member, local_time(now), upcoming=True)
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

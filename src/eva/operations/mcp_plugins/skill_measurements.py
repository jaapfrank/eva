"""Read existing skill measurements for the private dashboard and house clock."""
from datetime import datetime
import logging
from pathlib import Path
from typing import Any

from eva.operations.mcp_plugins.common import read_private_json


def _skill_check(directory: Path) -> dict[str, Any]:
    state = read_private_json(directory / "aide2-state.json", {})
    if "skill_check" not in state:
        return {}
    data = state["skill_check"]
    return data if isinstance(data, dict) and data else {"checked_at": None}


def _checked_time(data):
    stamp = data.get("checked_at")
    # Only expose the UTC timestamp format written by check_skills.
    if not isinstance(stamp, str) or len(stamp) != 20 or not stamp.endswith("Z"):
        return None
    try:
        value = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return value if value.isoformat().replace("+00:00", "Z") == stamp else None


def owner_report(directory: Path):
    data = _skill_check(directory)
    checked = _checked_time(data)
    if checked is None or checked > datetime.now(checked.tzinfo):
        return {}
    stamp = data["checked_at"]
    fields = ("skills", "checked", "cases", "passed", "failed", "untested", "repaired", "uses", "model_calls")
    measured = {"checked_at": stamp}
    if not all(type(data.get(k)) is int and 0 <= data[k] < 2**53 for k in fields):
        return measured
    # Failed source checks happen before any regression runs. Other failed
    # skills are also counted in checked, so summing both would count twice.
    unchecked = data["skills"] - data["checked"] - data["untested"]
    if (not 0 <= unchecked <= data["failed"] or data["passed"] > data["cases"]
            or data["repaired"] > data["checked"] or data["repaired"] > data["model_calls"]
            or data["failed"] + data["repaired"] > data["skills"] - data["untested"]
            or data["model_calls"] > data["checked"]
            or (not data["checked"] and data["cases"])
            or (not data["skills"] and data["uses"])):
        return measured
    return {**measured, **{k: data[k] for k in fields}}


def check_due(hub, now: datetime) -> bool:
    # Dashboard filtering must never trigger a new background assessment.
    report = _skill_check(hub.mp_dir)
    checked = _checked_time(report)
    if report and (checked is None or checked > now):
        logging.getLogger(__name__).warning("AIDE2 skill check deferred due to an invalid check time")
        return False
    last = report.get("checked_at")
    queued = any(entry["at"] > (last or "") for entry in hub.aide2.pending_skill_checks().values())
    return queued or checked is None or (now - checked).total_seconds() >= 14400

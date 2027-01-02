"""Use the configured Home Assistant to-do entity as Eva's grocery source."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

from eva.adapters.connectors.home_assistant_service_query import ha_todo_request

_DEFAULT_ENTITY = "todo.shopping_list"


def confirmed_change(before: list, verified: dict | None, op: str, *, label: str, target_id: str, done: bool | None) -> bool:
    """Only acknowledge a change observed on the shared list after writing."""
    if verified is None or verified.get("grocery_error"):
        return False
    after = verified["groceries"]
    if op == "add":
        previous_ids = {row["id"] for row in before}
        return any(row["label"] == label and row["id"] not in previous_ids for row in after)
    if op == "clear":
        return not any(row["done"] for row in after)
    if op == "remove":
        return not any(row["id"] == target_id for row in after)
    return done is not None and any(row["id"] == target_id and row["done"] == done for row in after)


class HomeAssistantGroceries:
    def __init__(self, entity: str, url: str, token: str, *, writable: bool, explicit: bool) -> None:
        self.entity = entity
        self.url = url
        self.token = token
        self.writable = writable
        self.explicit = explicit

    def read(self) -> dict[str, Any] | None:
        status, raw = ha_todo_request(self.url, self.token, self.entity, "get_items", {
            "status": ["needs_action", "completed"],
        })
        try:
            rows = json.loads(raw)["service_response"][self.entity]["items"] if status == 200 else None
        except (ValueError, KeyError, TypeError):
            rows = None
        if not isinstance(rows, list):
            # Only a confirmed absence of the default entity means this install uses Eva's list.
            if not self.explicit and status in {200, 400, 404} and ha_todo_request(self.url, self.token, self.entity, "state")[0] == 404:
                return None
            return {"groceries": [], "grocery_source": "home_assistant", "grocery_writable": False,
                    "grocery_error": "Boodschappenlijst van Home Assistant niet bereikbaar."}
        return {
            "groceries": [
                {"id": "ha:" + row["uid"], "label": row["summary"],
                 "detail": str(row.get("description") or ""), "for_whom": "Gezin",
                 "done": row.get("status") == "completed"}
                for row in rows
                if isinstance(row, dict) and isinstance(row.get("uid"), str) and row["uid"]
                and isinstance(row.get("summary"), str)
            ],
            "grocery_source": "home_assistant",
            "grocery_writable": self.writable,
        }

    def write(self, action: str, **fields: Any) -> bool:
        if not self.writable:
            return False
        return ha_todo_request(self.url, self.token, self.entity, action, fields)[0] == 200


def configured_ha_groceries(root: Path) -> HomeAssistantGroceries | None:
    lines: list[str] | None = None

    def setting(key: str) -> str:
        # Keep a snapshot only for this lookup, not across board requests.
        nonlocal lines
        if key in os.environ:
            return os.environ[key].strip()
        if lines is None:
            try:
                lines = (root / "runtime.env").read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
        for line in lines:
            name, sep, value = line.strip().partition("=")
            if sep and name == key:
                return value.strip().strip("'\"")
        return ""

    entity = setting("EVA_HOME_ASSISTANT_GROCERY_ENTITY")
    if entity.casefold() == "local":
        return None
    if not entity and not setting("EVA_HOME_ASSISTANT_URL"):
        return None
    from eva.operations.wall_dashboard_boards import resolve_runtime_ha_credentials

    url, token = resolve_runtime_ha_credentials(root)
    if entity and not re.fullmatch(r"todo\.[a-z0-9_]{1,96}", entity):
        # Misconfiguration must not silently open or mutate another list.
        return HomeAssistantGroceries("", "", "", writable=False, explicit=True)
    return HomeAssistantGroceries(
        entity or _DEFAULT_ENTITY, url, token, explicit=bool(entity),
        writable=setting("EVA_HOME_ASSISTANT_EFFECTS_ENABLED").casefold() == "true",
    )

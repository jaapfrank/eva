"""Report model and sandbox capabilities without running a user command or printing credentials."""
import json
import secrets
from dataclasses import replace

import httpx2 as httpx

from eva.adapters.connectors.programming_workspace import configured_programming_workspace
from eva.adapters.postgres.programming_actions import programming_descriptors


def diagnose():
    state = {"configuration": "absent", "service": "untested", "model_tools": [],
             "workspace_tools": [], "closed": None}
    try:
        client = configured_programming_workspace()
        if client is None:
            return state
        client = replace(client, timeout_seconds=min(12, client.timeout_seconds))
        state.update(configuration="configured", model_tools=sorted(d.name for d in programming_descriptors()))
    except (OSError, ValueError, TypeError):
        state["configuration"] = "invalid"
        return state
    attempt = secrets.token_hex(32)
    try:
        listing = client.request(attempt, secrets.token_hex(32), "list")
        names = {item["name"] for item in listing["tools"]}
        known = {"start_process", "read_process_output", "list_sessions",
                 "read_file", "write_file", "list_directory"}
        state["workspace_tools"] = sorted(names & known)
        state["service"] = "ready" if names == known else "unexpected_tools"
    except httpx.HTTPStatusError as exc:
        state["service"] = "denied" if exc.response.status_code in (401, 403) else "unavailable"
    except httpx.RequestError:
        state["service"] = "unreachable"
    except (OSError, ValueError, KeyError, TypeError):
        state["service"] = "invalid_credentials_or_response"
    finally:
        try:
            state["closed"] = client.close(attempt).get("closed") is True
        except (httpx.HTTPError, ValueError, OSError):
            state["closed"] = False
    return state


if __name__ == "__main__":
    result = diagnose()
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["service"] == "ready" and result["closed"] else 1)

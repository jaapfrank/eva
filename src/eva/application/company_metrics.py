"""Pure, company-scoped accounting on one complete export, never a stream of deltas.

Use opaque identifiers, EUR cents excluding VAT, and actual costs for the same
reporting period. This measures contribution, not profit or available cash.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from heapq import nsmallest

from eva.contracts.base import JSON_SAFE_INTEGER_MAX, validate_json_value

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-5][0-9]:[0-5][0-9]"
                   r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-5][0-9])")
_BASE = {"id", "channel", "test"}
_FIELDS = {"requests": _BASE | {"status", "due_at"},
           "orders": _BASE | {"paid_cents", "refunded_cents", "direct_cost_cents", "request_id"}}
_METRICS = ("requests", "open_requests", "overdue_requests", "unlinked_orders", "paid_orders", "fully_refunded_orders",
            "refunded_cents", "revenue_cents", "direct_cost_cents", "channel_cost_cents", "contribution_cents")


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Expected an opaque company, channel or record identifier")
    return value


def _timestamp(value):
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise ValueError("Expected an ISO timestamp with offset")
    try:
        return datetime.fromisoformat(value).astimezone(UTC).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise ValueError("Invalid snapshot timestamp") from None


def _cents(value):
    if type(value) is not int or not 0 <= value <= JSON_SAFE_INTEGER_MAX:
        raise ValueError("Expected non-negative integer euro cents")
    return value


def _records(snapshot, kind):
    records = {}
    if kind not in snapshot or not isinstance(snapshot[kind], list):
        raise ValueError("Missing or invalid record list")
    for row in snapshot[kind]:
        if (not isinstance(row, dict) or row.keys() - _FIELDS[kind] or type(row.get("test")) is not bool
                or ("test" in snapshot and row["test"] != snapshot["test"])):
            raise ValueError("Invalid record schema or test flag")
        key = _identifier(row.get("id"))
        _identifier(row.get("channel"))
        if kind == "requests":
            if row.get("status") not in ("open", "closed"):
                raise ValueError("Invalid request status")
            if row["status"] == "open" or row.get("due_at") is not None:
                row = dict(row, due_at=_timestamp(row.get("due_at")))
        else:
            if _cents(row.get("refunded_cents")) > _cents(row.get("paid_cents")):
                raise ValueError("Refund exceeds payment")
            if row.get("direct_cost_cents") is not None:
                _cents(row["direct_cost_cents"])
            if row.get("request_id") is not None:
                _identifier(row["request_id"])
        # Validate even a duplicate. Python equality equates True and 1.
        if records.setdefault(key, row) != row:
            raise ValueError("Conflicting rows for the same identifier")
    return records


def _total(values):
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


def _settled(requests, orders):
    settled = set()
    for order in orders.values():
        reference = order.get("request_id")
        if reference is not None:
            request = requests.get(reference)
            if (not request or request["test"] != order["test"] or request["channel"] != order["channel"]):
                raise ValueError("Unmatched order reference")
            if order["paid_cents"]:
                settled.add(reference)
    return settled


def _count_requests(channels, requests, settled, now):
    pending = []
    for row in requests.values():
        if row["test"]:
            continue
        bucket = channels[row["channel"]]
        bucket["requests"] += 1
        if row["status"] == "open" and row["id"] not in settled:
            due = datetime.fromisoformat(row["due_at"])
            bucket["open_requests"] += 1
            bucket["overdue_requests"] += int(due < now)
            pending.append((due, row["id"]))
    return [{key: requests[ref][key] for key in ("id", "channel", "due_at")} for _, ref in nsmallest(6, pending)]


def _count_orders(channels, orders, costs):
    for row in orders.values():
        if row["test"]:
            continue
        bucket = channels[row["channel"]]
        paid, refund = row["paid_cents"], row["refunded_cents"]
        # Costs from unpaid and returned orders need attribution too.
        bucket["unlinked_orders"] += int(row.get("request_id") is None)
        bucket["paid_orders"] += int(paid > refund)
        bucket["fully_refunded_orders"] += int(paid == refund > 0)
        bucket["refunded_cents"] += refund
        bucket["revenue_cents"] += paid - refund
        bucket["direct_cost_cents"] = _total((bucket["direct_cost_cents"], row.get("direct_cost_cents")))
    for name, bucket in channels.items():
        bucket["channel_cost_cents"] = (costs or {}).get(name)
        spent = _total((bucket["channel_cost_cents"], bucket["direct_cost_cents"]))
        bucket["contribution_cents"] = None if spent is None else bucket["revenue_cents"] - spent


def company_metrics(company_id: str, snapshot: dict | None, now: datetime) -> dict:
    """Summarise this company's live activity. Missing data never becomes a sale or a zero."""
    result: dict = dict.fromkeys(_METRICS)
    result.update(company_id=_identifier(company_id), as_of=None, status="missing",
                  channels={}, next_request=None, next_requests=[])
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("Expected timezone-aware evaluation time")
    if snapshot is None:
        return result
    if (not isinstance(snapshot, dict) or snapshot.get("company_id") != company_id
            or snapshot.keys() - {"company_id", "as_of", "requests", "orders", "channel_costs", "test"}
            or type(snapshot.get("test", False)) is not bool):
        raise ValueError("Unexpected export schema or company")
    result["as_of"] = _timestamp(snapshot.get("as_of"))
    if datetime.fromisoformat(result["as_of"]) > now:
        raise ValueError("Future snapshot")
    costs = snapshot.get("channel_costs")
    if costs is not None and not isinstance(costs, dict):
        raise ValueError("Expected channel costs by channel")
    for channel, amount in (costs or {}).items():
        _identifier(channel)
        if amount is not None:
            _cents(amount)
    requests = _records(snapshot, "requests")
    orders = _records(snapshot, "orders")
    settled = _settled(requests, orders)
    live = {row["channel"] for data in (requests, orders) for row in data.values() if not row["test"]}
    labels = live | set(costs or {})
    if len(labels) > 512:
        raise ValueError("Too many channels")
    if snapshot.get("test") or ((requests or orders) and not live):
        result["status"] = "test_only"
        return result

    channels = {name: dict.fromkeys(_METRICS, 0) for name in sorted(labels)}
    pending = _count_requests(channels, requests, settled, now)
    result.update(next_requests=pending, next_request=pending[0] if pending else None)
    _count_orders(channels, orders, costs)
    result.update({k: _total(row[k] for row in channels.values()) for k in _METRICS})
    if costs is None:
        result["channel_cost_cents"] = result["contribution_cents"] = None
    result.update(status="live", channels=channels)
    validate_json_value(result)
    return result

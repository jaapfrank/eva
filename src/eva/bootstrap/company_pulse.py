"""Run one company's local checks on Eva's existing idle heartbeat, independently of model availability."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta


class CompanyPulse:
    def __init__(self):
        self._last = None
        self._cursor = ""

    def consider(self, runtime, now, policy):
        if self._last is not None and timedelta(0) <= now - self._last < timedelta(
            minutes=2
        ):
            return
        self._last = now
        try:
            from eva.bootstrap.company_tools import check_owner, office_for
            from eva.bootstrap.dashboard_work_context import owner_turn
            from eva.bootstrap.private_followup import guest_present

            service = getattr(runtime, "_delegated_work_owner_service", None)
            office = office_for(service)
            if not office or not office.directory.is_dir() or guest_present():
                return
            policy()
            _, turn = owner_turn(runtime)

            def authorize():
                policy()
                check_owner(runtime, service, turn, now)

            authorize()
            companies = sorted(office.companies())
            if not companies:
                return
            # One source per idle pass. A faulty feed cannot starve the next company.
            self._cursor = next(
                (k for k in companies if k > self._cursor), companies[0]
            )
            brief = office.review(self._cursor, now, authorize, periodic=True)
            if brief:
                from eva.bootstrap.company_specialists import specialist_status

                office.check_results(
                    self._cursor,
                    brief,
                    lambda refs: specialist_status(service, turn, refs),
                    authorize,
                )
                return brief["evidence_id"]
        except Exception as exc:  # noqa: BLE001 - the private worker must survive one failed source
            logging.getLogger(__name__).warning(
                "Company review deferred type=%s", type(exc).__name__
            )
        return None


def business_options(runtime, member, now):
    """Offer only changed operational evidence to Eva's existing private initiative gate."""
    from eva.bootstrap.company_tools import office_for
    from eva.bootstrap.private_followup import guest_present
    from eva.operations.company_office import _read, source_digest

    service = getattr(runtime, "_delegated_work_owner_service", None)
    if not service or (member[1], member[4]) != (
        str(service.owner_principal_id),
        str(service.principal_binding_id),
    ):
        return []
    office = office_for(service)
    if not office or not office.directory.is_dir() or guest_present():
        return []
    candidates = []
    for key in office.companies():
        try:
            row = office.read(key)
            brief = row.get("brief")
            if (
                not brief
                or row["paused"]
                or not brief["current"]
                or not brief["material_change"]
                or not timedelta(0)
                <= now - datetime.fromisoformat(row["source"]["at"])
                < timedelta(days=2)
                or not timedelta(0)
                <= now - datetime.fromisoformat(row["history"][-1]["at"])
                < timedelta(days=1)
            ):
                continue
            alert = next(
                (
                    a
                    for a in brief["actions"]
                    if a["kind"] in {"request", "loss", "refund", "costs"}
                    and a["priority"] >= 78
                ),
                None,
            )
            if (
                not alert
                or source_digest(_read(office.snapshot(key))) != row["source"]["digest"]
            ):
                continue
            # One selected company per context. No customer fields or unrelated business figures.
            event = {
                "name": brief["name"],
                "at": row["history"][-1]["at"],
                "evidence": brief["evidence_id"],
                "reason": alert["reason"],
                "suggested_step": alert["next_step"],
                "execution_permission": False,
            }
            candidates.append(
                (
                    alert["priority"],
                    {
                        "topic": "Bedrijfsvoering van " + brief["name"],
                        "from": "00:00",
                        "until": "23:59",
                        "business_change": event,
                    },
                )
            )
        except (
            ValueError,
            KeyError,
            TypeError,
            RecursionError,
            AttributeError,
            OSError,
        ):
            continue
    return [option for _, option in sorted(candidates, key=lambda x: -x[0])[:4]]


def company_view(option):
    return {"board": {}, "business_change": option["business_change"]}

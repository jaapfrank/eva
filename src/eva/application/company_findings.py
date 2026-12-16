"""Private, read-only calculations and a measurement plan. No model or dispatch."""

from __future__ import annotations

from datetime import datetime
from fractions import Fraction

from eva.application.company_review import (
    _euros,
    _instant,
    experiment_codes,
    review_scope,
)


def _amount(value):
    return "onbekend" if value is None else _euros(value)


def _costs(row):
    return (
        f"Omzet na retouren {_euros(row['revenue_cents'])}, directe kosten "
        f"{_amount(row['direct_cost_cents'])}, kanaalkosten {_amount(row['channel_cost_cents'])}. "
        f"Bijdrage {_amount(row['contribution_cents'])}."
    )


def _channel(row):
    amount = row["contribution_cents"]
    text = _costs(row)
    if amount is None:
        return text + " De kostendekking is nog onzeker."
    residual = row["revenue_cents"] - row["direct_cost_cents"]
    if residual < 0:
        return text + f" Zelfs zonder kanaalkosten blijft er {_euros(-residual)} tekort."
    if amount < 0:
        return text + f" Er ontbreekt {_euros(-amount)} om quitte te spelen."
    return text + f" Bij deze omzet dekken de verkopen maximaal {_euros(residual)} aan kanaalkosten."


def _comparison(company, experiment, channels):
    ref, variant = experiment_codes(company, experiment)
    labels = f"A {ref}, B {variant}. "
    if ref not in channels and variant not in channels:
        return labels + (
            "Houd A ongewijzigd en wijzig bij B één onderdeel. Verdeel vergelijkbare aanvragen gelijk over beide. "
            "Vergelijk na afhandeling de bijdrage per aanvraag. Bij ontbrekende kosten blijft de uitkomst open."
        )
    for code in (ref, variant):
        if code not in channels or not channels[code]["requests"]:
            return labels + f"Vergelijking nog open. Voor {code} ontbreken aanvragen."
        if channels[code]["open_requests"]:
            return labels + f"Vergelijking nog open. Op {code} staan nog aanvragen open."
        if channels[code].get("unlinked_orders") != 0:
            return (
                labels
                + f"Vergelijking nog open. Voor {code} ontbreken bevestigde koppelingen tussen orders en aanvragen."
            )
        if channels[code]["contribution_cents"] is None:
            return labels + f"Vergelijking nog open. Voor {code} ontbreken kosten."
    a, b = (channels[c] for c in (ref, variant))
    left = Fraction(a["contribution_cents"], a["requests"])
    right = Fraction(b["contribution_cents"], b["requests"])
    return labels + (
        f"Bijdrage per geregistreerde aanvraag, afgerond op centen. A {_euros(round(left))} "
        f"({a['requests']}), B {_euros(round(right))} ({b['requests']}). "
        f"B min A {_euros(round(right - left))}. Controleer of groepen en meetperiodes vergelijkbaar zijn."
    )


def _goal(profile, value):
    target = profile.get("target_cents")
    text = f"Termijn {_instant(profile['due_at']):%d-%m-%Y %H.%M UTC}. " if profile.get("due_at") else ""
    if target is None:
        return text + "Geen doelbedrag opgegeven. Toets het resultaat aan het afgesproken doel."
    text += f"Beoogde bijdrage {_euros(target)}. "
    if value is None:
        return text + "Verschil onbekend."
    if value < target:
        return text + f"Nog {_euros(target - value)} te overbruggen binnen dezelfde meetperiode."
    if value == target:
        return text + "De geregistreerde bijdrage is gelijk aan het doelbedrag."
    return text + f"De geregistreerde bijdrage ligt {_euros(value - target)} boven het doelbedrag."


def company_findings(profile: dict, metrics: dict, now: datetime) -> dict:
    """Prepare a bounded brief from the same validated profile and company_metrics as the review."""
    now, stale, current = review_scope(profile, metrics, now)
    company = profile["company_id"]
    findings: list[dict] = []

    def add(kind, subject, text):
        findings.append({"kind": kind, "subject": subject, "text": text})

    channels = metrics["channels"] if current else {}
    if current:
        summary = (
            f"Open aanvragen {metrics['open_requests']}, waarvan te laat {metrics['overdue_requests']}. "
            f"Betaalde bestellingen na volledige retouren {metrics['paid_orders']}. " + _costs(metrics)
        )
        for request in metrics["next_requests"][:6]:
            due = _instant(request["due_at"])
            state = "Termijn verstreken" if due < now else "In behandeling te nemen"
            add(
                "request", request["id"], f"{state} via {request['channel']}. Termijn {due:%d-%m-%Y %H.%M UTC}."
            )
        unlinked = metrics.get("unlinked_orders")
        if unlinked:
            count = "1 bestelling" if unlinked == 1 else f"{unlinked} bestellingen"
            summary += f" Voor {count} ontbreekt het aanvraagnummer."
        ranked = sorted(
            channels,
            key=lambda key: (
                channels[key]["contribution_cents"] is not None,
                channels[key]["contribution_cents"] or 0,
                key,
            ),
        )
        for name in ranked[:3]:
            add("channel", name, _channel(channels[name]))
    else:
        if metrics["status"] == "test_only":
            summary = "Alleen proeven beschikbaar. Deze tellen niet mee als verkoop."
        elif metrics["status"] == "missing":
            summary = "Nog geen bron voor aanvragen, betalingen en kosten. De bedrijfsresultaten zijn onbekend."
        elif stale:
            summary = "De laatste stand is minstens 48 uur oud. De actuele uitkomst is onbekend."
        else:
            summary = "De export past niet bij de voorbereidingsfase. De uitkomst blijft open."
        add(
            "baseline",
            "Meetplan",
            "Neem per kanaal één fictieve aanvraag, een dubbele melding van dezelfde "
            "betaling en een volledige retour. Verwacht één verwerkte betaling en één retour. "
            "De echte verkoopcijfers moeten gelijk blijven.",
        )

    add("goal", profile["goal"], _goal(profile, metrics["contribution_cents"] if current else None))
    for experiment in list(dict.fromkeys(profile.get("experiments", [])))[:3]:
        add("experiment", experiment, _comparison(company, experiment, channels))
    return {"company_id": company, "summary": summary, "findings": findings}

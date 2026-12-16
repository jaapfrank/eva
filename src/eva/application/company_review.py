"""Prioritise internal work from a company's validated profile and accounting evidence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from eva.contracts.canonical_json import canonical_sha256


def _instant(value: str) -> datetime:
    when = datetime.fromisoformat(value)
    if when.utcoffset() is None:
        raise ValueError("A company deadline or snapshot must include a time zone")
    try:
        return when.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("Invalid company timestamp") from exc


def _euros(cents: int) -> str:
    return f"{'-' if cents < 0 else ''}€{abs(cents) // 100},{abs(cents) % 100:02d}"


def _operations(metrics, now, add):
    for request in metrics["next_requests"][:2]:
        due = _instant(request["due_at"])
        late = due < now
        deadline = "De termijn verstreek op" if late else "De termijn loopt tot"
        add(
            "request",
            request["id"],
            98 if late else 87 if due - now <= timedelta(days=1) else 79,
            f"Aanvraag {request['id']} via {request['channel']} staat open in de bron. "
            f"{deadline} {due:%d-%m-%Y %H.%M UTC}.",
            "Controleer eerst of de aanvraag inmiddels is afgehandeld. Zo ja, vergelijk de status met de bron. "
            "Zo nee, zet de ontbrekende gegevens en een passend conceptantwoord op een rij.",
        )

    if metrics["contribution_cents"] is None:
        add(
            "costs",
            "",
            83,
            "De bijdrage is onbekend doordat kosten ontbreken.",
            "Ga per kanaal na welke directe kosten of kanaalkosten ontbreken. Laat ontbrekende bedragen open.",
        )
    losses = sorted(
        (row["contribution_cents"], channel)
        for channel, row in metrics["channels"].items()
        if row["contribution_cents"] is not None and row["contribution_cents"] < 0
    )
    if losses:
        amount, channel = losses[0]
        add(
            "loss",
            channel,
            89,
            f"De bijdrage via {channel} is {_euros(amount)}.",
            "Splits het tekort uit naar inkoop, terugbetalingen en kanaalkosten. Bereken wat nodig is om quitte te spelen.",
        )
    if metrics["refunded_cents"]:
        add(
            "refund",
            "",
            78,
            f"De bron vermeldt {_euros(metrics['refunded_cents'])} aan terugbetalingen.",
            "Controleer de gevolgen voor de bijdrage per kanaal en welke oorzaken nog onbekend zijn.",
        )
    if (
        metrics["requests"] > metrics["open_requests"]
        and not metrics["paid_orders"]
        and not metrics["refunded_cents"]
    ):
        add(
            "conversion",
            "",
            65,
            "De bron vermeldt afgesloten aanvragen zonder betaalde bestelling.",
            "Controleer de koppeling tussen aanvraag en betaling. Onderzoek daarna waar aanvragen blijven steken.",
        )


def _experiment(name, row):
    # A channel can only be evaluated by its own exact key. Its totals do not prove causation.
    if row is None:
        return (
            f"Voor de proef ‘{name}’ zijn geen afzonderlijke actuele kanaalcijfers beschikbaar.",
            "Werk een vergelijking uit met een meetcode, een vergelijkbare uitgangssituatie en een stopcriterium.",
        )
    amount = row["contribution_cents"]
    requests = "1 aanvraag" if row["requests"] == 1 else f"{row['requests']} aanvragen"
    orders = (
        "1 betaalde bestelling" if row["paid_orders"] == 1 else f"{row['paid_orders']} betaalde bestellingen"
    )
    reason = f"Ik zie bij ‘{name}’ {requests} en {orders}. De bijdrage is {'onbekend' if amount is None else _euros(amount)}."
    if amount is None:
        step = "Bepaal welke kosten nog ontbreken voordat je een oordeel over de proef geeft."
    elif amount <= 0 or not row["paid_orders"]:
        step = "Onderzoek de uitval en toets of een aangepaste proef de kosten kan dekken."
    else:
        step = "Vergelijk met een periode zonder de proef en bepaal hoe je de uitkomst kunt herhalen."
    return reason, step


def experiment_codes(company: str, name: str) -> tuple[str, str]:
    """Opaque, stable labels for independent reference and variant cohorts."""
    token = canonical_sha256({"company": company, "experiment": name})[:16]
    return "a-" + token, "b-" + token


def review_scope(profile: dict, metrics: dict, now: datetime) -> tuple[datetime, bool, bool]:
    company = profile["company_id"]
    stage = profile.get("stage", "prelaunch")
    status = metrics["status"]
    if not company or metrics["company_id"] != company or now.utcoffset() is None:
        raise ValueError("Company or clock mismatch")
    if stage not in ("prelaunch", "live") or status not in ("live", "missing", "test_only"):
        raise ValueError("Unrecognised company or data status")

    now = now.astimezone(UTC)
    as_of = _instant(metrics["as_of"]) if status != "missing" else now
    if as_of > now:
        raise ValueError("Invalid future reporting time")
    stale = status == "live" and now - as_of >= timedelta(days=2)
    return now, stale, stage == "live" and status == "live" and not stale


def company_review(profile: dict, metrics: dict, now: datetime) -> dict:
    """Prepare a bounded decision list. Reads require a matching company, never confer authority."""
    company = profile["company_id"]
    stage = profile.get("stage", "prelaunch")
    status = metrics["status"]
    now, stale, current = review_scope(profile, metrics, now)
    actions: list[dict] = []

    def add(kind, subject, priority, reason, next_step, *, needs_owner=False):
        identity = canonical_sha256({"company_id": company, "kind": kind, "subject": subject})
        actions.append(
            {
                "id": identity,
                "kind": kind,
                "priority": priority,
                "reason": reason,
                "next_step": next_step,
                "needs_owner": needs_owner,
            }
        )

    if current:
        _operations(metrics, now, add)
    elif stage == "prelaunch" and status == "live":
        add(
            "verify_stage",
            "",
            100,
            "De export geldt als echte bedrijfsdata terwijl het bedrijf in voorbereiding staat.",
            "Laat de eigenaar de bedrijfsfase en de scheiding van testgegevens controleren.",
            needs_owner=True,
        )
    elif stale:
        add(
            "refresh",
            "",
            96,
            "De cijfers zijn minstens 48 uur oud.",
            "Vergelijk een nieuwe stand met de laatste registratie voordat je open aanvragen of marges beoordeelt.",
        )
    else:
        reason = "Er zijn alleen testgegevens." if status == "test_only" else "De bedrijfsgegevens ontbreken."
        add(
            "baseline",
            "",
            55 if stage == "prelaunch" else 85,
            reason,
            "Bepaal welke gegevens per kanaal nodig zijn om van aanvraag tot betaling en terugbetaling te meten.",
        )

    blockers = list(dict.fromkeys(profile.get("blockers", [])))
    experiments = list(dict.fromkeys(profile.get("experiments", [])))
    for blocker in blockers:
        add(
            "blocker",
            blocker,
            91,
            f"‘{blocker}’ staat het doel ‘{profile['goal']}’ in de weg.",
            "Bepaal de oorzaak, de kleinste herstelstap en waarmee je kunt aantonen dat het knelpunt is opgelost.",
        )
    for experiment in experiments:
        channels = metrics["channels"] if current else {}
        if any(code in channels for code in experiment_codes(company, experiment)):
            add(
                "experiment",
                experiment,
                60,
                f"Voor ‘{experiment}’ zijn meetgegevens van de proef beschikbaar.",
                "Controleer of beide groepen vergelijkbaar zijn en welke kosten en open aanvragen nog ontbreken.",
            )
        else:
            add("experiment", experiment, 60, *_experiment(experiment, channels.get(experiment)))

    target = profile.get("target_cents")
    due = _instant(profile["due_at"]) if profile.get("due_at") else None
    if target is not None and (type(target) is not int or target < 0):
        raise ValueError("Invalid contribution goal")
    urgency = 90 if due and now >= due else 82 if due and due - now <= timedelta(days=1) else 42
    reason = f"Bedrijfsdoel ‘{profile['goal']}’."
    if due:
        reason += f" Termijn {due:%d-%m-%Y %H.%M UTC}."
    if target is not None:
        value = metrics["contribution_cents"] if current else None
        reason += f" Doel voor de bijdrage {_euros(target)}."
        if value is not None:
            reason += f" Actuele bijdrage {_euros(value)}."
            if value < target:
                reason += f" Verschil {_euros(target - value)}."
                urgency = max(urgency, 72)
        else:
            reason += " De actuele bijdrage is onbekend."
    goal: dict = {"goal": profile["goal"], "target_cents": target, "due_at": due.isoformat() if due else None}
    add(
        "goal",
        goal,
        urgency,
        reason,
        "Vergelijk de beschikbare resultaten met het doel en onderbouw welke volgende stap het meeste verschil maakt.",
    )

    # A refreshed but otherwise identical snapshot should not restart work or notify anyone.
    evidence = canonical_sha256(
        {
            "company_id": company,
            "stage": stage,
            "goal": goal,
            "strategy": profile.get("strategy"),
            "blockers": blockers,
            "experiments": experiments,
            "stale": stale,
            "urgency": urgency,
            "facts": {k: v for k, v in metrics.items() if k != "as_of"} if current else {"status": status},
            "priorities": {a["id"]: a["priority"] for a in actions if a["kind"] == "request"},
        }
    )
    previous = profile.get("last_evidence_id")
    return {
        "company_id": company,
        "evidence_id": evidence,
        "material_change": bool(previous and previous != evidence),
        "actions": sorted(actions, key=lambda a: -a["priority"])[:6],
    }

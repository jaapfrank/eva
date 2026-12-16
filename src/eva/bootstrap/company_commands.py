"""Parse changes only from the owner's actual message, never from a model or export."""

from __future__ import annotations

import re
from datetime import datetime

from eva.contracts.canonical_json import canonical_sha256


def mentions(text, companies):
    return [
        key
        for key, name in companies.items()
        if any(
            re.search(r"(?<!\w)" + re.escape(s.casefold()) + r"(?!\w)", text.casefold())
            for s in (name, key)
        )
    ]


def command(turn, companies):
    if (
        turn.reply_context is not None
        or turn.media_context is not None
        or not turn.text.isprintable()
    ):
        return None
    text = re.sub(
        r"^(?:(?:hé |hey )?eva[, ]+)", "", turn.text.strip(), flags=re.IGNORECASE
    ).rstrip(".!")
    if text.casefold() in {
        "mijn bedrijven",
        "bedrijfsbeheer",
        "bedrijfsoverzicht",
        "bedrijfsupdate",
    }:
        return "list", None, {}
    create = re.fullmatch(
        r"(?:voeg bedrijf (.+?) toe met als doel |bedrijf toevoegen (.+?) \| )(.+)",
        text,
        re.IGNORECASE,
    )
    if create and "?" not in text:
        name = (create[1] or create[2]).strip()
        key = re.sub("[^a-z0-9]+", "-", name.casefold()).strip("-")[:48]
        return (
            "create",
            key,
            {"company_id": key, "name": name, "goal": create[3], "stage": "prelaunch"},
        )
    # A shorter prefix must not consume the rest of another company's name as the new goal.
    for key, name in sorted(companies.items(), key=lambda row: -max(map(len, row))):
        company = "(?:" + re.escape(name) + "|" + re.escape(key) + ")"

        def match(pattern, company=company):
            return re.fullmatch(
                pattern.replace("COMPANY", company), text, re.IGNORECASE
            )

        if match(
            r"(?:bedrijfsupdate|bedrijfsstatus|bedrijfsplan)(?: (?:voor|van))? COMPANY\??"
        ):
            return "summary", key, {}
        if match(
            r"(?:(?:start|doe) (?:de |een )?bedrijfsanalyse (?:voor|van) COMPANY|"
            r"laat (?:je |de )?specialisten COMPANY analyseren)"
        ):
            return "specialists", key, {}
        if match(r"pauzeer (?:het )?bedrijfsbeheer (?:van|voor) COMPANY"):
            return "pause", key, {}
        if match(r"hervat (?:het )?bedrijfsbeheer (?:van|voor) COMPANY"):
            return "resume", key, {}
        if "?" in text:
            continue
        change = match(
            r"(?:zet|stel) (?:het )?(?:bedrijfs)?doel (?:van|voor) COMPANY (?:in op|op) (.+)"
        )
        if change:
            return (
                "edit",
                key,
                {"goal": change[1], "target_cents": None, "due_at": None},
            )
        target = match(r"bijdragedoel COMPANY (\d{1,10}) euro voor (\d{4}-\d\d-\d\d)")
        if target:
            from zoneinfo import ZoneInfo

            deadline = datetime.fromisoformat(target[2]).replace(
                tzinfo=ZoneInfo("Europe/Amsterdam")
            )
            return (
                "edit",
                key,
                {"target_cents": int(target[1]) * 100, "due_at": deadline.isoformat()},
            )
        stage = match(
            r"zet (?:de )?bedrijfsfase (?:van|voor) COMPANY op (voorbereiding|live)"
        )
        if stage:
            return (
                "edit",
                key,
                {"stage": "live" if stage[1].casefold() == "live" else "prelaunch"},
            )
        item = match(r"(knelpunt|experiment) COMPANY (toevoegen|verwijderen) (.+)")
        if item:
            field = "experiments" if item[1].casefold() == "experiment" else "blockers"
            return (
                "change_list",
                key,
                {
                    "field": field,
                    "add": item[2].casefold() == "toevoegen",
                    "value": item[3],
                },
            )
    return None


def message_ref(turn):
    return canonical_sha256(
        [
            turn.tenant_id,
            turn.installation_id,
            turn.principal_id,
            turn.conversation_id,
            turn.message_id,
            turn.text,
        ]
    )


def compact(brief):
    metrics = brief["metrics"]
    if not brief["current"]:
        return {
            **brief,
            "metrics": {k: metrics[k] for k in ("status", "as_of", "company_id")},
            "recent": [],
        }
    return {
        **brief,
        "metrics": {
            **metrics,
            "channels": dict(list(metrics["channels"].items())[:8]),
            "channels_truncated": len(metrics["channels"]) > 8,
        },
    }


def summary(brief, jobs):
    first = brief["actions"][0]
    prepared = brief["prepared"]
    lines = [
        brief["name"]
        + " · "
        + ("voorbereiding" if brief["stage"] == "prelaunch" else "bedrijfsvoering"),
        "Doel — " + brief["goal"],
        prepared["summary"],
    ]
    if first["kind"] == "blocker":
        lines.append("Eerst oplossen — " + brief["blockers"][0].rstrip(".") + ".")
    else:
        lines.extend([first["reason"], first["next_step"]])
    for item in prepared["findings"]:
        if item["kind"] == "baseline" or (
            item["kind"] == "goal" and brief.get("target_cents") is not None
        ):
            lines.append(item["text"])
    if brief.get("experiments"):
        lines.append("Voorbereide proeven")
        lines.extend("• " + idea for idea in brief["experiments"][:3])
    if brief["metrics"]["as_of"]:
        from zoneinfo import ZoneInfo

        stamp = datetime.fromisoformat(brief["metrics"]["as_of"]).astimezone(
            ZoneInfo("Europe/Amsterdam")
        )
        lines.append(f"Bronstand {stamp:%d-%m-%Y om %H.%M} Nederlandse tijd")
    if jobs:
        lines.append("Afzonderlijke analyses")
        for job in jobs:
            status = {
                "admitted": "ingepland",
                "call_started": "bezig",
                "succeeded": "afgerond",
                "failed": "fout bij uitvoering",
                "stopped": "gestopt",
                "expired": "verlopen",
            }
            latest = job["evidence_id"] == brief["evidence_id"]
            lines.append(
                f"{job['role']} — {status.get(job['state'], 'status onbevestigd')}"
                + ("" if latest else " (eerdere stand)")
            )
            if latest and job.get("advice"):
                lines.append("Advies — " + job["advice"])
    return "\n".join(dict.fromkeys(lines))[:3200]
